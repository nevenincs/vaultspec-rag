---
tags:
  - '#audit'
  - '#live-indexing-defects'
date: '2026-12-03'
modified: '2026-12-03'
body_schema: 'body-v2'
body_hash: 'sha256:660dbeafedc42e74fd0e053ce159353076794712132f1d6a2127c9854f3a0a7f'
related:
  - "[[2026-12-03-live-indexing-defects-plan]]"
---

# `live-indexing-defects` audit: `Integrated live indexing fixes`

## Scope

Reviewed the local integration of S01, S02 and S04–S17 against `02b45449e`, including the prepared merge of S02, S06 and S07 over `d3d772c6c`. Checked ordered publication, bounded GPU ownership, ledger connection lifetime, donor eligibility and job status projections. The accepted GPU pipeline and throughput decisions govern the write lane. The canonical status decision governs the job payload.

## Findings

### eta-projection | high | The combined jobs route used the pre-merge step reader

The F7 completion estimate referred to the private `_job_progress_step` after S11 replaced it with the shared `job_progress_step`. A code job could fail while shaping its rate and ETA. The integration preview uses the canonical reader in `src/vaultspec_rag/server/_routes_jobs.py`. The mixed-file ETA test and the lifecycle and status tests passed on the reconciled preview.

### ledger-owner-thread | medium | The async writer needed its own read scope

S02 keeps SQLite handles local to their owner thread. S01 moved storage acknowledgment and receipt commits to the CPU writer. The reconciled writer enters one read scope on its first task and releases it on that thread during shutdown. The regression test failed with entry removed and passed after restoration. The scoped read observes committed resets from peers and each writer transaction gets its own connection.

### per-attempt-cleanup | medium | Both telemetry paths must settle before phase completion

The S06/S07 conflict was confined to the `finally` block in `src/vaultspec_rag/indexer/_consumer_pipeline.py`. The integration preserves donor snapshot detachment and chunk work finalization before publishing phase completion. The donor setup is factored into one per-run invocation.

## Recommendations

The reconciled preview passed package Ruff lint and format, `ty`, changed-path basedpyright and 176 focused tests. Guard mutation output, the paired repository measurements, and the complete feature verification report are in the operator's run directory. The reconciled changes are merged at `5a8065c80`. On that commit 340 focused tests passed, including the watcher rebuild, jobs CLI and substitution guard. The full CPU tier at intermediate `d3d772c6c` reported 8,782 passes, 23 failures, 15 errors and 25 skips. Seven affected regression or guard failures were addressed in the integration. The S03 live ABBA reduced request and upsert time with REST64 while the end-to-end median increased. All four runs verified the same publication and durable segment evidence. F1 provides the measured write-overlap mitigation under the existing limits. Focused integration verdict is PASS. The broad CPU tier was run on the intermediate revision and has outstanding host-dependent failures.
