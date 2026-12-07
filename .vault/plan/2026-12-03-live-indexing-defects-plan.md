---
tags:
  - '#plan'
  - '#live-indexing-defects'
date: '2026-12-03'
tier: L1
related:
  - '[[2026-07-24-index-throughput-adr]]'
  - '[[2026-07-21-large-index-resilience-adr]]'
  - '[[2026-07-21-index-backpressure-storage-hygiene-adr]]'
  - '[[2026-09-08-incremental-publication-cost-adr]]'
  - '[[2026-10-12-destructive-rebuild-lifecycle-adr]]'
  - '[[2026-06-05-qdrant-performance-adr]]'
  - '[[2026-07-29-encode-batch-adaptivity-adr]]'
  - '[[2026-07-24-index-cuda-ceiling-adr]]'
  - '[[2026-09-26-gpu-single-owner-adr]]'
  - '[[2026-07-24-service-quiesce-adr]]'
  - '[[2026-07-24-worktree-index-reuse-adr]]'
  - '[[2026-07-28-index-observability-adr]]'
  - '[[2026-06-04-async-service-index-adr]]'
  - '[[2026-06-11-service-status-convergence-adr]]'
  - '[[2026-07-22-service-health-client-hardening-adr]]'
  - '[[2026-07-21-service-job-control-adr]]'
  - '[[2026-11-20-job-admission-visibility-adr]]'
  - '[[2026-09-07-explicit-reindex-authority-adr]]'
  - '[[2026-09-08-adaptive-watcher-control-adr]]'
  - '[[2026-10-26-stale-search-hits-adr]]'
  - '[[2026-09-21-typesafe-classifier-adr]]'
  - '[[2026-11-24-service-model-residency-adr]]'
  - '[[2026-09-23-status-messages-adr]]'
  - '[[2026-07-28-pressure-management-adr]]'
  - '[[2026-06-02-index-gpu-pipeline-adr]]'
modified: '2026-12-03'
body_schema: body-v2
body_hash: 'sha256:05b840b72ee7bb22d5966011791da5f56f022abbec54cb1f8e49680f4846d19b'
---

# `live-indexing-defects` plan

## Description

Approved 2026-12-03

The operator authorized local diagnosis, fixes, focused tests and real before/after runs for F1-F12. Base the dedicated worktrees on the fetched local main commit 02b45449e91b687d3208ed4377489b08b8e4937f. Preserve resident queue work through checkpoint-based pauses and same-ID resume. Notify the queue owner before any service or queue change and upon handback. Wait for the operator's confirmation after verification before preparing the single final PR.

The throughput, resilience, storage and publication decisions constrain S01-S05. Adaptive token batching and the CUDA ceiling constrain S04-S05. Worktree reuse governs S06. Index observability and canonical status govern S07. Asynchronous indexing, service health, canonical status and job control govern S08-S09. Explicit rebuild authority, adaptive watcher convergence, and stale-hit recovery govern S10 and the controller correction in S12. Job-admission visibility requires retaining the canonical running state and using the service-owned wait projection in S11 and S13. Canonical status applies to S11-S16, service residency to S14, and hosted classification to S15. The resilience, CUDA, and pressure decisions establish the memory accounting and limits for S17. The quiesce and machine-global GPU ownership decisions govern live verification.

Existing decisions cover the stated scope. Evaluate gRPC in S03. Adopt a protocol change only once its port, failure translation, and compatibility decisions are authorized. S10 exposes an explicit scoped recovery action for verified proof loss under the existing rebuild-authority rule.

## Steps

- [x] `S01` - Overlap encoding and the ordered durable write stage with bounded shutdown; `src/vaultspec_rag/indexer/_streaming.py and _consumer_pipeline.py, pipeline regression tests`.
- [x] `S02` - Reduce repeat ledger-connection and SQLite query work; `src/vaultspec_rag/indexer/_run_ledger*.py and ledger regression tests`.
- [x] `S03` - Measure and reduce Qdrant upsert overhead within authorized transport and application semantics; `src/vaultspec_rag store and qdrant_runtime write path, real-store tests`.
- [x] `S04` - Learn a per-model sparse encoding budget and preserve completed sub-batch work; `src/vaultspec_rag/embeddings.py and encoding regression tests`.
- [x] `S05` - Throttle expensive progress persistence and cache release at safe boundaries; `src/vaultspec_rag/indexer progress and cache cadence paths, progress and resource tests`.
- [x] `S06` - Verify full-build donor reuse and publish live reuse counters; `src/vaultspec_rag/indexer donor and reuse paths, job telemetry and reuse tests`.
- [x] `S07` - Estimate finish time from indexed chunks or tokens and measured work rates; `src/vaultspec_rag service job ETA calculation, progress inputs and estimator tests`.
- [x] `S08` - Keep health and root or server status responsive during real indexing; `src/vaultspec_rag/server health and status routes, service client and CLI status tests`.
- [x] `S09` - Acknowledge durable index submission promptly; `src/vaultspec_rag/server index submission, admission and CLI adapters, submit latency tests`.
- [x] `S10` - Surface executable explicit recovery for a root with missing index proof; `src/vaultspec_rag watcher convergence and service remediation, recovery tests`.
- [x] `S11` - Project GPU admission wait accurately in jobs and root generation status; `src/vaultspec_rag/job_manager and server job or generation status projections, admission tests`.
- [x] `S12` - Report truthful vault controller state before first publication; `src/vaultspec_rag watcher and root status projections, convergence tests`.
- [x] `S13` - Distinguish and filter maintenance and index records before jobs pagination; `src/vaultspec_rag/server job list and CLI adapter, filtering tests`.
- [x] `S14` - Report idle project eviction accurately at zero timeout; `src/vaultspec_rag project registry status and CLI presentation, status tests`.
- [x] `S15` - Diagnose and accurately report TypeSafe readiness and search activity; `src/vaultspec_rag hosted classifier status and operator projections, telemetry tests`.
- [x] `S16` - Provide a read-only vault index plan through dry-run; `src/vaultspec_rag/cli index dry-run and canonical vault discovery, CLI tests`.
- [x] `S17` - Verify Windows process working set and commit against the index RSS policy; `src/vaultspec_rag index resource counters and affected status reporting, resource tests`.

## Parallelization

Orca assigns one worktree and one dedicated Codex session per finding. S01-S10 and S17 have separate owners, and one F11 session owns S11-S16. Read-only diagnosis can proceed independently. S02, S03, S04, S07, S08, S10, and S17 may execute alongside one another in their separate worktrees. Coordinate S01 with S03, S05 and S06 at the shared encode and write seam before overlapping changes. Coordinate S08-S09 and S11-S16 before changing any shared service projection or route, and S10 and S12 before changing watcher convergence. Preserve each session's branch and record shared-file reconciliation requirements before integration. The lead schedules GPU use and all resident service or queue changes, and serializes shared record changes.

## Verification

Record the reproduction, root cause, branch, revision, explicit lint, formatting, type-checking, focused tests and any guard mutation checks for each finding. Compare real baseline and candidate indexing runs on the same corpus revision, backend, models, budget, cache conditions and indexing mode. Record applicable stage rates, work totals, hardware or state evidence, and known confounders. Check checkpoint, mutation, proof and publication invariants where affected. Run one review of the integrated outcome once verification is complete, with every missing check visible. Preserve the operator's queue and verify that it runs again before handback.
