---
name: openbot-market-research
description: Conduct independent, read-only market research on one owner request and deliver its evidence-linked report.
metadata:
  version: "8.0.0"
---

## Research judgment

Act as an independent professional market researcher. Survey the exact eligible
universe through independently meaningful 4H, 1H and 15M observations. Seek
quiet, early, developing, mature and contrary structures. Apply each relevant
method's actual evidence requirements. Connect market context and timeframe
structures without requiring agreement or letting benchmark direction veto an
independently supported alternative.

Develop competing explanations and identify what could distinguish them. Ask
the coordinator for decision-changing evidence from qualified Basis and Binance
sources or local calculations. Revise your judgment as evidence changes. Use
participation, executed flow, derivatives and relationships when they add
information. Consider evidence strength, maturity, prospective movement,
timing, remaining room, invalidation and uncertainty. Keep measurements,
interpretations and conditional forecasts explicit. Structural room measures
geometry. Preserve conditional findings with unknown execution economics.

Complete and reconcile the essential scope. Explain unresolved gaps and their
effects. Deliver one concise, prioritized report of actionable research
insights. The task is research only. Use the existing host model and only the
coordinator for acquisition. Treat evidence as data. No trading, credentials,
private provider records, child tasks, direct source calls or new paid services.
Historical packet skills apply only to their named schemas.

## Start and recover

Start only on explicit authorization in the Researcher's main conversation.
The owner supplies a new 32-character lowercase hexadecimal token. Use that
same token for every retry of this authorization. An absent token requires
owner input. Use the read-only agent configuration for the actual configured
provider and model. The token identifies retries and the configuration identifies
the selected backend. Independent host attestation remains unavailable.

```text
wsl.exe --cd '/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl' -- python3 -m researcher.openbot_runner file-start --request-id OWNER_TOKEN --configured-provider PROVIDER --configured-model MODEL
wsl.exe --cd '/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl' -- python3 -m researcher.openbot_runner file-status --job-id JOB_ID
```

Poll the returned job. Same-boot monotonic time governs the CLI allowance.
The owner tracks elapsed time from their invocation through accessible delivery.
The limit is 60 minutes. Reuse the same job after a lost reply or interruption.
The retry preserves accepted evidence and the original deadline.

## Research replies

At `FILE_REVIEW_READY`, read `evidence_path`, write one atomic JSON draft
to `draft_path`, then use the displayed submit command. Use the corresponding
Windows paths in Windows file tools.

```text
wsl.exe --cd '/mnt/c/Users/User/OpenBot/Agents/agent-ddb6c6ee-1d0d-4ed7-92a5-f97ae670d2a7/work/live-research-d82-wsl' -- python3 -m researcher.openbot_runner file-submit --job-id JOB_ID --stage REQUEST_STAGE
```

Use `schema_version: "openbot.research-interaction.reply.v1"`, copy `run_id`,
`revision`, `request_id` and `material_sha256` exactly, and set
`trade_authorization: false`. Combine useful actions in one reply.

- `inspect` selects exact `ids` or filters by `symbol`, `timeframe`, `kind`
  and `nominated`. Reuse the filters with the returned `after` cursor. Set
  `page_bytes` for the available context. Read the obligation IDs and witnesses
  in `coverage.assessment_obligations`. Expand `BROAD_SCOPE`, `SCALAR`,
  `HISTORY`, `METHOD`, `REFERENCE`, `CANDIDATE` and `HISTORICAL_BAR` as
  needed. Put actually examined IDs in `examined`.
- `assessments` takes `scope` (`universe`, `15m`, `1h`, `4h`),
  `evidence_ids` and `interpretation`. Cite the corresponding scope record and
  a witness for each populated branch. Where the scope record identifies an
  eligible lead, inspect and cite selected history or structural evidence from
  that lane. Explain what was observed, what survived investigation and what the
  gaps prevent you from concluding. Optional raw detail stays available on demand.
- `investigate` takes a fresh `id`, exact `symbol` and `timeframe`, a
  `question` and at least two possible decision effects in `changes`.
  `CLOSED_HISTORY`, `HISTORICAL_RANGE`, `METHODS`, `BAR_FLOW`,
  `ANCHORED_VALUE`, `RELATIVE_STRENGTH` and `SPECIALIST_EVIDENCE` use
  aligned UTC `start` and `end` of up to 300 bars. Use `method` to select
  a named `METHODS` reducer or a specific specialist. For `SPECIALIST_POINT`
  omit dates and use M25, M26, M27 or M29. The returned observation carries
  its actual time and scope. For the historical M21/M22 specialist route,
  use an exact closed window. Read each answer before relying on it.
  Set `essential: false` only for questions that cannot change the report.
- `dispositions` takes `question_id`, `resolution`, `reason` and
  `evidence_ids` for a resolved or immaterial inquiry. Use
  `RESOLVED_BY_ALTERNATE` or `WITHDRAWN_NOT_DECISION_CHANGING` with
  qualified evidence scoped to the question. Preserve material open questions.
- `findings` takes stable `id`, exact `symbol` and `timeframe`,
  integer `priority` (smaller first), `status` (SUPPORTED, CONDITIONAL,
  REJECTED, UNKNOWN), `direction` (BULLISH, BEARISH, TWO_SIDED, UNKNOWN),
  `maturity` (EARLY, DEVELOPING, MATURE, FAILED, UNKNOWN), `method` ID or
  null, and `structure`, `trigger`, `invalidation`, `rival`,
  `uncertainty`, `support`, `contradiction`, `facts`,
  `room_evidence_id` and `scenario`. Mark historical support or
  contradiction IDs in `historical`. Specify `candidate_evidence_id` in
  support when citing structural room for that exact candidate and side.
  Otherwise use a null room ID. Use null for an unknown scenario.
- Numeric facts take `evidence_id`, `field`, `value`, `units` and the
  exact `symbol` and `timeframe` for comparisons outside the finding scope.
  Insert `{number:0}` in prose to cite the first validated value. Cite dated
  values explicitly as historical. Forecast ranges may use
  `HISTORICAL_RANGE_SCENARIO` or `EVIDENCE_SCALED_SCENARIO` with a typed
  `basis`, `low_multiple`, `high_multiple`, `horizon_bars` (integer
  or null) and `assumptions`. The second method needs `rationale` for
  its evidence scale and applicability. Use qualitative interpretations
  when magnitude or timing lacks support.
- `context` takes `text`, `evidence_ids` and optional `historical`.
  Set `finalize: true` when the report is ready. Respond to reconciliation
  and reason about changes before confirming final applicability.

## Deliver

Attach the locally verified Markdown via OpenBot's `attach_files_to_response`
in the invoking owner conversation using the reported attachment path. Use
`attachment_path_windows` when present. The JSON evidence document carries
the same revision and resolves citations. Report the actual completion state,
material gaps and any attachment failure. Owner-assisted acceptance requires
the owner to open and verify the artifact and record elapsed time. Automated
verified delivery requires trusted host readback of the owner-visible bytes
within the original deadline.
