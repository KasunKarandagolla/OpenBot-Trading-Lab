# Qualification acceptance matrix

Percentages use equal weight per bullet in section 18 of the assignment. Unexecuted and unverified criteria count as unsatisfied.

| Area | Acceptance criterion | Outcome and proof |
| --- | --- | --- |
| Technical | Original failure accurately investigated | Satisfied. Original job, archives, read-only host DB, ACP log, and baseline implementation agree on the missed handoff and timeout. The cause of the host error remains unknown. |
| Technical | Historical evidence reconciled | Satisfied. Exact inventory, cutoffs, qualified coverage and nomination overlap are retained. |
| Technical | Valid isolated replay | Satisfied. Fresh ID, frozen clock, retained inputs, validated request binding and original interaction engine. |
| Technical | Relevant file-exchange operations verified | Satisfied. Three scripted rounds, malformed binding rejected, pagination, investigation, assessment, finding, external context and partial report classification. |
| Technical | Preserve original identity and qualification | Satisfied. All 44,520 original rows compare equal. Derived replay calculations carry new IDs and retained inputs. |
| Technical | No live provider acquisition | Satisfied. Replay worker ran in a verified private network namespace. The original job did not run again. |
| Technical | Document remaining technical limitations | Satisfied. Missing historical sources, navigation constraints, host limits and publication edge case documented. |
| AI analytical | Actual OpenBot model executes replay | Unsatisfied. NOT_EXECUTED. |
| AI analytical | Receives and acts on the formal packet | Unsatisfied. No replay model turn. |
| AI analytical | Meaningful evidence inspection and interpretation | Unsatisfied. Scripted inspection is technical evidence only. |
| AI analytical | Autonomous investigative behavior | Unsatisfied. |
| AI analytical | Evidence-linked report or justified analytical incomplete outcome | Unsatisfied. No actual model report. |
| AI analytical | Workload and timing independently reviewable | Unsatisfied. Deterministic timing exists, model timing does not. |
| Operational | Progress visibility examined | Satisfied. Inspected both original and replay state, TODO, acceptance and terminal behavior. |
| Operational | Relevant interruption and recovery tested | Satisfied in the isolated file-exchange scope. Live-worker loss of client tested before and after acceptance. Focused tests cover dead worker and final marker recovery. Actual ACP interruption was not reproduced. |
| Operational | Observed limitations documented | Satisfied. Same-job handoff, reboot/worker death, session status, timing display and publication size documented. |
| Operational | Owner can determine actual completion or failure | Unsatisfied. Coordinator and local publication verified. Host owner-visible artifact readback and actual model outcome remain unverified. |

**Technical 7/7 (100%). AI analytical 0/6 (0%). Operational 3/4 (75%).** The technical result is limited to the isolated research stage. Final supervisory approval and comprehensive live qualification are outside this result.
