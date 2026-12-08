"""Runtime configuration resolution."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from vaultspec_core.config import (
    VaultSpecConfig as BaseConfig,
)
from vaultspec_core.config import (
    env_value,
)
from vaultspec_core.config import (
    get_config as get_base_config,
)
from vaultspec_core.env_values import BOOL_SHAPE, parse_bool
from vaultspec_core.logging_config import resolve_log_level

from .._model_pins import (
    DENSE_MODEL_ID,
    RERANKER_MODEL_ID,
    committed_manifest,
    committed_revision,
)
from .._sparse_profile import SPARSE_MODEL_ID
from ._paths import read_persisted_local_only
from ._registry import entry
from ._schema import (
    ENV_OVERRIDE_MAP,
    SETTING_BOUNDS,
    checked_setting,
    comma_separated,
    setting_rejection,
)
from ._types import (
    STATUS_DIR_DEFAULT,
    VALID_PREPROCESS_MODES,
    EnvVar,
    ModelRepo,
    OperatorBinary,
    OperatorBinaryPairError,
    PreprocessMode,
)

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

#: The settings keys that are halves of an operator binary: which pair each
#: is read through, and where it sits in that pair. Two native executables
#: can be supplied this way, and neither half of either is usable alone.
_OPERATOR_BINARY_HALVES: dict[str, tuple[str, int]] = {
    "qdrant_binary": ("qdrant_operator_binary", OperatorBinary._fields.index("path")),
    "qdrant_binary_sha256": (
        "qdrant_operator_binary",
        OperatorBinary._fields.index("sha256"),
    ),
    "monitor_binary": (
        "monitor_operator_binary",
        OperatorBinary._fields.index("path"),
    ),
    "monitor_binary_sha256": (
        "monitor_operator_binary",
        OperatorBinary._fields.index("sha256"),
    ),
}


class VaultSpecConfigWrapper:
    """Wraps VaultSpecConfig to provide RAG-specific attributes.

    Proxies attribute access to the underlying ``BaseConfig``,
    falling back to ``_RAG_DEFAULTS`` when the base config lacks a
    RAG-specific key.

    Resolution order for RAG keys:
    1. CLI override (stored via ``overrides`` dict at construction)
    2. Environment variable (via ``ENV_OVERRIDE_MAP``)
    3. The persisted local-only marker (``local_only`` only)
    4. ``_RAG_DEFAULTS`` value

    The resolved value is then coerced and range-checked under the module's
    coercion and validation policy, both on construction and on every read.

    Attributes:
        _RAG_DEFAULTS: Default values for RAG-specific configuration
            keys not present on the base ``VaultSpecConfig``.
        SETTING_BOUNDS: Module-level table of admissible ranges, keyed by
            settings key; every numeric default must appear in it.
        _base: The underlying ``VaultSpecConfig`` instance that
            provides project-level settings.
    """

    _RAG_DEFAULTS: ClassVar[dict[str, Any]] = {
        "qdrant_url": None,
        "qdrant_api_key": None,
        "qdrant_quantization": None,
        # Supervised qdrant server mode. ``qdrant_server`` opts the
        # resident service into spawning the pinned Rust qdrant binary
        # as a loopback child and routing stores at it. Server mode is
        # the assumed backend: an adversarial A/B on a 469k-chunk corpus
        # measured a ~54x end-to-end win, so the default points at the
        # mode that scales. Local mode stays a first-class explicit
        # opt-out via ``local_only``; ``qdrant_server`` itself remains
        # the redundant server-mode env knob. The server's HTTP port
        # defaults to one below the service port (8766); its gRPC
        # listener binds one below that. ``qdrant_binary`` overrides
        # binary resolution entirely (air-gapped escape hatch).
        # Server storage is shared and multi-root (per-root data is
        # namespaced collections inside it), so it lives under the
        # managed service directory, never a project data dir.
        "qdrant_server": True,
        # First-class local-backend opt-out. When true, the resident
        # service uses the per-project on-disk store regardless of the
        # server-mode default; it is the deliberate, trivially
        # selectable escape hatch for CI, offline, and small-project
        # hosts. Effective server mode is ``qdrant_server and not
        # local_only`` (see ``effective_server_mode``), so local-only
        # always wins over the server default.
        "local_only": False,
        "qdrant_port": 8765,
        "qdrant_binary": None,
        # The SHA256 the operator declares for ``qdrant_binary``. Required
        # with it and meaningless without it: the managed install is checked
        # against digests compiled into this package, and a binary this
        # package did not download has no such digest, so the operator
        # supplies one or the binary is never run. Read both halves through
        # ``qdrant_operator_binary``, which refuses one without the other.
        "qdrant_binary_sha256": None,
        "qdrant_storage_dir": "~/.vaultspec-rag/qdrant-server/storage",
        # The monitor executable an operator supplies instead of the one this
        # release provides, and the SHA256 they declare for it. Never
        # required: an installation obtains and verifies its own monitor
        # without either. Read both halves through
        # ``monitor_operator_binary``, which refuses one without the other.
        "monitor_binary": None,
        "monitor_binary_sha256": None,
        # Where the monitor's per-target release archive is published. The
        # download URL is ``{base}/{tag}/{archive}``, the layout a generic
        # mirror preserves, so a mirror is a different base and nothing else.
        # The digests the download is checked against ship in the package:
        # this moves where the bytes come from, never which bytes are
        # accepted.
        "monitor_release_base_url": "https://github.com/nevenincs/vaultspec-rag/releases/download",
        # Hosts a redirect may land on while fetching the monitor. The base
        # URL's own host serves the first request whatever this says.
        "monitor_download_hosts": (
            "github.com,release-assets.githubusercontent.com,"
            "objects.githubusercontent.com"
        ),
        # Managed qdrant binary provisioning. Starting the service on a host
        # is consent to fetch what the service needs, the binary as much as
        # the model weights, so the switch ships on; turning it off restores
        # failing with the install command when no binary resolves.
        "qdrant_auto_provision": True,
        # The release channel. The download URL is
        # ``{base}/v{version}/{asset}``, the layout generic mirrors preserve,
        # so a mirror is a different base and nothing else. The digests a
        # download is checked against stay code constants: this moves where
        # the bytes come from, never which bytes are accepted.
        "qdrant_release_base_url": "https://github.com/qdrant/qdrant/releases/download",
        # Hosts a redirect may land on while downloading. The base URL's own
        # host serves the first request whatever this says; these are the
        # hosts that request is allowed to be redirected to. The default is
        # the upstream path as it is today and as it was before the asset
        # host last moved. Comma-separated, like the other list settings.
        "qdrant_download_hosts": (
            "github.com,release-assets.githubusercontent.com,"
            "objects.githubusercontent.com"
        ),
        # Scheduled storage maintenance (auto-prune). The daemon's hourly
        # maintenance tick reclaims time-confirmed dangling namespaces:
        # empty (zero-point) orphans after a continuous grace window,
        # point-bearing orphans after a longer window and only once a
        # snapshot archive succeeded. Grace clocks persist in the storage
        # manifest, unknown/unverifiable namespaces are never auto-touched,
        # and per-cycle reclaims are capped. The archive tree is bounded by
        # age and total size.
        "storage_autoprune": True,
        # Float, not int: fractional minutes are the test seam for
        # seconds-scale cadences, and env coercion is default-type-driven.
        "storage_autoprune_interval_minutes": 60.0,
        "storage_autoprune_grace_hours": 24.0,
        "storage_autoprune_grace_hours_data": 168.0,
        # Ephemeral-orphan window: an orphaned namespace whose root was
        # under the OS temp directory draws this instead of either window
        # above. Both signals are needed and each is weak alone - the root
        # was always throwaway AND it is provably gone - which is stronger
        # evidence of death than the point count the other two windows key
        # on. Point count still selects the TIER within this choice, so a
        # point-bearing one is still archived before it is dropped; only
        # the waiting period changes. An absent root on an unreachable
        # volume classifies unverifiable rather than orphaned and never
        # reaches this window at all.
        "storage_autoprune_grace_hours_ephemeral": 24.0,
        "storage_autoprune_archive_retention_days": 30.0,
        # 64.0, not the original 20.0: the ephemeral window above makes every
        # temp-rooted orphan eligible on the first cycle after it lands, and
        # sweep_archive evicts oldest-first with no floor on age, so a cap
        # already near full turns over within one or two cycles of that
        # drain - collapsing the 30-day retention above to about one cycle
        # exactly when the evidence is most wanted. 64.0 covers a full
        # ephemeral drain plus the non-temp orphans behind it. This is real,
        # ongoing disk cost accepted deliberately for that headroom, not a
        # one-time allowance; once the backlog clears it is mostly unused.
        "storage_autoprune_archive_max_gb": 64.0,
        "storage_autoprune_max_per_cycle": 16,
        # Ephemeral idle-TTL tier: a temp-rooted namespace whose
        # persisted last_indexed stamp is older than this is treated as
        # dangling even though its root still exists - the leak signature
        # is a harness temp dir that outlives its usefulness but never
        # disappears. Runs through the same empty/data tiers, archive
        # gate, and per-cycle cap as orphan reclamation. 0 disables.
        "storage_autoprune_ephemeral_idle_hours": 72.0,
        # Automatic repair of a demonstrably shrunken index. When a search
        # proves a collection holds fewer points than its publication
        # claims, the service requests one non-destructive reconciliation
        # through the ordinary job machinery. Disabling leaves detection
        # and reporting intact - the status surface then says so honestly
        # rather than pretending the shrink is being handled.
        "integrity_auto_repair": False,
        # Geometry reconcile. Collections created before per-collection
        # preallocation was bounded keep their original segment target
        # forever, because collection creation is the only place the bound
        # was applied and it returns early for an existing collection. The
        # maintenance tick converges them in place: non-destructive, no
        # point movement, and measured to reclaim 63-84% per collection.
        # Capped per cycle so a large drifted backend converges over
        # several ticks instead of saturating disk in one.
        "storage_reconcile": True,
        "storage_reconcile_max_per_cycle": 4,
        # Per-collection convergence budget. A collection that has not
        # settled by then is reported as still converging and retried on a
        # later cycle - never as failed, and never with a reclaim figure.
        "storage_reconcile_budget_seconds": 300.0,
        "data_dir": ".vault/data/search-data",
        "qdrant_dir": "qdrant",
        "status_dir": STATUS_DIR_DEFAULT,
        "log_file": "service.log",
        "graph_ttl_seconds": 300.0,
        "embedding_batch_size": 64,
        # Inner sub-batch size passed to SentenceTransformer.encode().
        # SentenceTransformer sorts each call's input by sequence
        # length, then processes ``encode_batch_size``-item sub-batches
        # of the sorted list. Vault inputs are heading-aware chunks
        # capped at ``vault_chunk_chars`` (~750 BPE tokens) and
        # length-sorted per slice, so padding waste is bounded and a
        # larger sub-batch keeps the tensor cores fed. The bucketed
        # encode's OOM backoff halves this under memory pressure.
        # (The former value of 8 dated from whole-document inputs that
        # ranged from 200 to 8000 chars; #68 wall-clock work.)
        "embedding_encode_batch_size": 32,
        "max_embed_chars": 8000,
        # Hard cap on the sequence length the model is allowed to
        # process. ``max_embed_chars=8000`` truncates text to ~2000
        # tokens for typical Qwen3 BPE; capping ``max_seq_length`` at
        # 2048 prevents the model from advertising 32 k context, which
        # otherwise leaks into kernel-selection heuristics and wastes
        # attention memory on padded sequences.
        "embedding_max_seq_length": 2048,
        # Number of worker processes for parallel codebase chunking (#155).
        # tree-sitter AST chunking is CPU-bound and holds the GIL for both
        # parse and traverse, so a process pool (not threads) is required to
        # use multiple cores. ``0`` means "auto" - resolve to
        # ``os.process_cpu_count()`` at run time. ``1`` forces the serial
        # in-process path (useful for small trees, debugging, or environments
        # where spawning workers is undesirable).
        "index_chunk_workers": 0,
        # Inner encode sub-batch for the CODEBASE path, decoupled from the
        # vault path's small ``embedding_encode_batch_size`` (#155). Code
        # chunks are short (<=1500 chars) and length-sorted, so the padding
        # pathology that justifies 8 for variable-length vault docs does not
        # apply; a larger sub-batch keeps the GPU's tensor cores fed and
        # raises encode throughput. The bucketed encode's OOM backoff
        # still halves this on memory pressure.
        "embedding_code_encode_batch_size": 32,
        # Inner encode sub-batch for the DOCUMENT path, decoupled from the vault
        # and code sub-batches. Document fragments are bounded at the model's
        # full sequence window (~2048 tokens), roughly 2.7x the vault chunk's
        # token volume, so a batch of 32 window-sized fragments is far more
        # activation memory than the vault batch was sized for. A smaller
        # sub-batch keeps the per-forward working set within the indexing
        # budget; the bucketed encode's OOM backoff still halves it under
        # pressure.
        "embedding_document_encode_batch_size": 12,
        # Token budget per planned dense encode bucket. Inputs are split into
        # contiguous buckets whose estimated footprint (items x padded
        # longest item, at the calibration divisor below) stays within
        # this budget, bounding activation memory by construction where a
        # bare item count leaves it unbounded. At 3 chars per estimated
        # token, 24000 keeps typical content at or near the full 32-item
        # cap: code chunks up to 2250 chars fill the cap, and a 3000-char
        # vault chunk plans 24-item buckets. A worst-case bucket of
        # near-truncation items (8000 chars, ~2667 estimated tokens)
        # carries 9, whose real footprint of ~2000 tokens per item lands
        # near 18k - the conservative estimate buys OOM headroom on the
        # long-chunk tail rather than costing typical throughput. The
        # learned OOM ceiling clamps this budget under pressure and stays
        # the safety authority.
        "embedding_encode_token_budget": 24_000,
        # Upper bound on the sparse planning budget. Each sparse token costs
        # vocabulary-wide activations, so every call cuts this to the padded
        # tokens whose reserved peak fits the device allowance under the CUDA
        # ceiling and allocator fraction below.
        "embedding_sparse_encode_token_budget": 24_000,
        # Chars-to-tokens calibration divisor for the bucket planner's
        # estimate. 3 deliberately equals the documented-conservative
        # ``document_chunk_chars_per_token``: both sit on a memory-safety
        # path where under-estimating chars-per-token (over-estimating
        # tokens) is the safe direction. Measured Qwen3 tokenisation of
        # ordinary source runs ~3.8 chars/token, so 3 covers it with
        # margin; pathologically token-dense text (digit tables, hex ids)
        # reaches ~1 char/token and is not chased by the estimate - the
        # learned token ceiling and the bucket-scoped OOM retry absorb it
        # at the cost of a discarded bucket, never a wedged run.
        "embedding_encode_chars_per_token": 3,
        # Flush the CUDA caching allocator every N codebase embed slices
        # instead of every slice (#155). Per-slice flushing (the #68 RSS fix)
        # forces a device sync each iteration; throttling to every N slices
        # removes most of those syncs while still bounding allocator growth to
        # N slices' worth of transient activations. ``1`` restores per-slice
        # flushing.
        "index_cache_flush_slices": 8,
        # Flush cadences for the vault and document embed paths, mirroring
        # the codebase throttle above. Both DEFAULT TO 1 (flush every
        # slice), which is byte-for-byte the historical behavior of these
        # paths. Raising either is measurement-gated: per-slice flushing
        # may be load-bearing against allocator fragmentation on a CUDA
        # ceiling that counts reserved memory, so flip only after peak
        # reserved-memory and OOM validation on real full rebuilds in a
        # coordinated GPU window.
        "vault_cache_flush_slices": 1,
        "document_cache_flush_slices": 1,
        # Minimum total source bytes before AUTO worker selection
        # (``index_chunk_workers=0``) engages the process pool (#155). Spawn
        # workers cost ~0.3s each to start, so on small/medium trees the pool
        # is slower than serial chunking; below this threshold the auto path
        # stays serial. An explicit ``index_chunk_workers`` >= 1 bypasses this
        # gate. 8 MiB sits comfortably above the measured serial/parallel
        # crossover while still parallelising any large codebase.
        "index_parallel_min_bytes": 8 * 1024 * 1024,
        # Dense-encoder backend (#155). "torch" is the
        # default and only validated path on this CUDA-13 build; "onnx" is
        # experimental and opt-in (requires sentence-transformers[onnx-gpu] in
        # an onnxruntime-compatible CUDA environment) and degrades to torch on
        # any failure. ``dense_onnx_file`` is the cached O4 model relative path.
        "dense_backend": "torch",
        "dense_onnx_file": "onnx/model_O4.onnx",
        "embedding_model": DENSE_MODEL_ID,
        "embedding_dimension": 1024,
        "sparse_enabled": True,
        "sparse_model": SPARSE_MODEL_ID,
        "reranker_enabled": True,
        "reranker_model": RERANKER_MODEL_ID,
        # The commit the dense and reranker models are fetched and loaded
        # at. Unset is the usual state and does not mean unpinned: a default
        # model then uses the commit compiled into this package, the only
        # one its committed file digests describe. Setting one names another
        # commit, which is honoured and reported as unpinned, because no
        # digest here covers it. A model the operator named has no compiled
        # commit, so unset leaves the hub's default branch to decide.
        "embedding_model_revision": None,
        "reranker_model_revision": None,
        # The hub the three models above are downloaded from. The default is
        # the hub client's own, so an unset value changes nothing; a mirror
        # is a different base that keeps the hub's path layout. It reaches
        # the client through ``publish_model_hub_endpoint``, never through a
        # read of this key at download time: the client fixes its endpoint
        # when it is imported.
        "hf_endpoint": "https://huggingface.co",
        # The longest one model fetch may take, every repository together.
        # A download that receives too little is stopped long before this by
        # the progress floor; this bounds one that keeps receiving just
        # enough. Four hours fetches the default models several times over on
        # a 10 Mbit/s link.
        "model_fetch_deadline_seconds": 14400.0,
        "reranker_batch_size": 32,
        # Token bound for CrossEncoder inputs. The reranker scores
        # token-bounded full candidate content; its tokenizer truncates
        # each (query, content) pair to this length. 1024 covers a
        # 3000-char vault chunk or a 1500-char code chunk plus query.
        "reranker_max_length": 1024,
        # Heading-aware vault chunk budget in characters. One Qdrant
        # point per chunk; ~3000 chars is ~750 BPE tokens, well inside
        # the 2048-token encoder cap with the title header prepended.
        "vault_chunk_chars": 3000,
        # Intent-aware vault ranking. The prior multiplies each vault
        # result's calibrated rerank score by a per-(doc_type, status)
        # weight from the active intent profile (see
        # ``intent_weight_profiles``), then a per-type cap bounds how many
        # results of one doc_type may occupy the returned page. Default
        # intent is orientation (surfaces active ADRs); ``debug`` inverts
        # toward exec/audit. Set ``vault_intent_ranking_enabled`` false to
        # restore the bare-reranker ordering. ``vault_intent_type_cap=0``
        # disables the cap.
        "vault_intent_default": "orientation",
        "vault_intent_ranking_enabled": True,
        "vault_intent_type_cap": 4,
        # Worker-thread pool partitioning: interactive searches and
        # long-running index jobs draw from separate capacity limiters
        # so reindex runs can never exhaust the threads that serve
        # searches. Saturation beyond a limiter queues callers.
        "search_concurrency": 16,
        "index_job_concurrency": 4,
        # Encode-seam vector reuse. When indexing a root, the single
        # consumer thread may retrieve already-computed dense and sparse
        # vectors by deterministic point id from sibling donor namespaces
        # and adopt them for chunks whose stored payload content matches
        # byte-for-byte, GPU-encoding only the misses - a fork of an
        # already-indexed tree then skips the encode that dominates the
        # rebuild. Default on; set false to disable every donor lookup and
        # encode every chunk exactly as before - the paranoia escape hatch
        # and the A/B lever that restores baseline behaviour in one flip.
        "index_reuse_enabled": True,
        "mcp_port": 8766,
        "log_level": "WARNING",
        "service_idle_ttl_seconds": 1800,
        # Whether a service start loads the model set before it reports
        # ready. Off, the service is up in seconds and the first search or
        # index work that needs a model waits for the load instead.
        "service_prewarm": True,
        "service_max_projects": 16,
        # Client-side request bounds, in seconds. The search bound is generous
        # because a cold rebuild-class query can sit behind model load; the
        # admin bound covers lifecycle calls that should answer promptly.
        "service_search_timeout_seconds": 300.0,
        # Caller-requested publication convergence is separately bounded from
        # the transport timeout. Zero permits only an instantaneous readiness check.
        "search_freshness_wait_max_seconds": 30.0,
        "service_admin_timeout_seconds": 30.0,
        # A pause waits for in-flight work to drain before it reports. Longer
        # than one compute slice, so a pause of a busy service does not refuse
        # work that was about to finish; shorter than the admin bound, or the
        # caller's transport deadline fires first and the operator gets a bare
        # timeout instead of the envelope naming what is still holding.
        "service_pause_drain_timeout_seconds": 20.0,
        # Reindex admits a domain before it queues, and code admission scans
        # the whole tree. That work is proportional to the repository, not to
        # a lifecycle round trip, so it cannot share the admin bound: a large
        # tree blows a 30 s deadline while the service goes on to accept and
        # run the job, and the caller reports a failure that did not happen.
        "service_reindex_timeout_seconds": 900.0,
        # Readiness bound for the managed qdrant child. A large store was
        # measured opening in ~131 s, so this is generous by design; operators
        # with larger stores raise it rather than patching the supervisor.
        "qdrant_ready_timeout_seconds": 300.0,
        # Bound startup I/O and CPU pressure while overlapping collection opens.
        "qdrant_collection_load_concurrency": 2,
        # Per-source retention policy for every operational log managed by the
        # resident service. Service and Qdrant each receive this full budget;
        # the values are not divided across sources.
        #
        # One generation is sized to the reader's per-source scan budget. A
        # generation larger than that budget has a head no operator can reach
        # through the service's own log surface: the reader walks back from
        # the newest bytes and stops at the budget, so the excess is retained,
        # rotated, and never returned. Keeping the two equal means every byte
        # written is a byte something can read back.
        "managed_log_max_bytes": 2097152,
        "managed_log_backup_count": 5,
        # Nonterminal records are exact-addressable and therefore cannot be
        # evicted. Refuse excess admission at this bound instead of growing an
        # unbounded active registry or silently losing controllable work.
        "job_max_nonterminal": 64,
        # Maximum time for service shutdown to wait for cooperative indexing
        # unwind. This accommodates the code indexer's existing bounded
        # producer/consumer drain while ensuring the daemon never waits
        # indefinitely for acknowledgement.
        "job_shutdown_timeout_seconds": 300.0,
        # Preserve the current operation-level store behavior as explicit
        # policy. Later run-policy integration clamps each attempt and sleep
        # to the remaining durable no-progress budget.
        "store_operation_timeout_seconds": 120.0,
        "store_write_retry_attempts": 5,
        "store_write_retry_base_seconds": 0.5,
        "store_write_retry_max_seconds": 8.0,
        # Resource-bounded indexing. A durable unit is one file segment; the
        # weighted queue must admit at least one segment. Byte bounds include
        # text, vector, sparse, payload, and Python-container estimates.
        "index_segment_max_chunks": 64,
        "index_segment_max_bytes": 8 * 1024 * 1024,
        "index_queue_max_chunks": 512,
        "index_queue_max_bytes": 128 * 1024 * 1024,
        # Liveness is time since storage-confirmed durable progress, never a
        # total run deadline. Fifteen minutes contains a failed write ladder
        # while allowing healthy long-running indexes to continue indefinitely.
        "index_no_progress_timeout_seconds": 900.0,
        # Persistent watcher retry/circuit policy. Jitter is a symmetric
        # fraction applied to the bounded exponential delay.
        "watch_retry_base_seconds": 30.0,
        "watch_retry_max_seconds": 1800.0,
        "watch_retry_jitter_fraction": 0.1,
        "watch_circuit_failure_threshold": 3,
        # Absolute admitted process ceilings. The per-run budget may freeze a
        # lower ceiling relative to its starting baseline. The allocator cap
        # preserves device headroom for concurrent search before model load.
        "index_rss_ceiling_mib": 16384.0,
        # CUDA ceiling override. ``0`` means auto-derive from the real device:
        # total device memory minus ``index_cuda_headroom_mib``. A positive value
        # is an authoritative operator override that raises OR lowers the
        # effective ceiling, replacing the former one-way clamp against a fixed
        # 12 GiB profile constant that a 16 GiB card could never raise.
        "index_cuda_ceiling_mib": 0.0,
        # Memory reserved below the device total when the CUDA ceiling is
        # auto-derived: leaves room for the driver, concurrent search, and
        # allocator fragmentation. On a 16 GiB card this yields a ~14 GiB
        # indexing ceiling instead of the flat 12 GiB.
        "index_cuda_headroom_mib": 2048.0,
        "index_cuda_allocator_fraction": 0.8,
        # Free device memory, in MiB, required before this process may load
        # model stacks onto the GPU. Read once per process before the first
        # load: below this figure the load is refused rather than allowed to
        # starve the card and every other consumer on it. The ceilings above
        # bound the work an already-resident process does; this one decides
        # whether it becomes resident at all.
        #
        # The floor must cover the resident stack a load is about to create
        # PLUS the largest legitimate demand that stack then places on top of
        # its own residency. Sizing it to residency alone is the trap: on a card
        # already holding one tenant, the free memory left over still clears
        # such a floor, so a second stack is admitted - and two residencies plus
        # one peak exceed the device, which is precisely the arrangement the
        # gate exists to refuse.
        #
        # Zero, the default, means derive it from the CUDA demand the configured
        # support profile declares - the same declaration the per-job ceiling is
        # derived from. A shipped absolute would be a statement about one
        # machine: sized to a large card it refuses every load on a smaller one,
        # permanently, because free memory can never reach it; sized to a small
        # one it under-protects a larger card, where two stacks still collide
        # beneath the figure it names. The demand is a property of the models,
        # so it is the workload that sets this and not the hardware.
        #
        # A positive value is an authoritative operator override in MiB, for a
        # card whose owner knows it better than any derivation can.
        "gpu_admission_floor_mib": 0,
        # Named profile definitions and corpus dimensions live in
        # ``index_profiles``; this selects the service default.
        "index_support_profile": "managed-service",
        # Filesystem-watcher / auto-reindex knobs (#143/#144). The
        # resident service auto-reindexes on file change; ``watch_enabled``
        # is the sole opt-out (``False`` => pull-only service). The
        # Adaptive policy owns timing as related lower/upper bounds. The two
        # older fixed-delay settings remain readable and, when explicitly
        # supplied without their adaptive counterpart, map debounce to both
        # coalescing bounds and cooldown to the cooling ceiling.
        "watch_enabled": True,
        "watch_debounce_ms": 2000,
        "watch_cooldown_s": 30.0,
        "watch_coalesce_min_seconds": 2.0,
        "watch_coalesce_max_seconds": 30.0,
        "watch_cooling_max_seconds": 120.0,
        "watch_maximum_freshness_seconds": 300.0,
        "watch_measurement_reevaluation_seconds": 5.0,
        "watch_batch_path_limit": 10_000,
        "watch_scope_max_paths": 100_000,
        "watch_scope_max_bytes": 8 * 1024 * 1024,
        # Document-preprocessing two-state.
        # ``default`` lets a root's ``.vaultragpreprocess.toml`` rules run once
        # the operator has approved that root's exact policy: the config is
        # repo-authored code that executes with the operator's privileges, so
        # the repository alone never authorises it. ``off`` is the kill switch
        # (no rule ever runs, approved or not). Env resolution lives in the
        # ``preprocess_mode`` property: ``VAULTSPEC_RAG_PREPROCESS=off`` forces
        # off, unset means default.
        "preprocess_mode": "default",
        # Document-preprocessing hook knobs (#185). The source-size cap
        # (``_MAX_FILE_SIZE``) is relaxed for files matched by a preprocess
        # rule; this cap instead bounds the *emitted* text a preprocessor
        # produces, so a 12 MB PDF that distils to 40 KB indexes while a
        # runaway extractor that emits tens of MB is skipped.
        "preprocess_max_emitted_bytes": 10 * 1024 * 1024,
        # Document split budget. The effective character bound for one
        # document chunk derives from the dense model's token window
        # (``embedding_max_seq_length``) multiplied by this declared
        # chars-per-token ratio, so the limit tracks a model change instead
        # of silently drifting as a hardcoded character count would. The
        # ratio is deliberately conservative (typical English BPE runs ~4
        # chars per token; token-dense content such as tables and numbers
        # runs lower), so a full chunk stays inside the window rather than
        # being truncated by the encoder. The overlap keeps a fragment
        # boundary from severing context mid-sentence.
        "document_chunk_chars_per_token": 3,
        "document_chunk_overlap_chars": 256,
        # Strip HTML tags to plain text before chunking ``.html`` sources
        # (#185 adjacent ask). Default on: raw markup wastes ~1/3 of each
        # chunk's budget and pollutes results with navigation boilerplate.
        # Falls back to raw-markup chunking on any parse error.
        "html_strip": True,
        # Code-search noise profile. Domains are
        # the labels from ``_domain.classify_domain``. ``hide`` domains are
        # dropped from code results by default (reversible per call with
        # ``--include-domain``); ``demote`` domains stay visible but take a
        # ``code_noise_demote_penalty`` score subtraction so production code
        # ranks first. Shipped defaults hide the duplicate/derivative trees
        # (agent worktree clones, generated output) and demote tests, docs,
        # locale tables, and vendored third-party code. Comma-separated strings
        # so a project config or env var can override the set.
        "code_noise_hide_domains": "worktree,generated",
        "code_noise_demote_domains": "tests,docs,locale,vendored",
        # Score subtraction applied to a demoted code result (calibrated rerank
        # scores live in [0, 1]); large enough to sink noise below production
        # near-ties, small enough to leave a demoted hit recoverable and
        # visible. ``0`` disables demotion.
        "code_noise_demote_penalty": 0.3,
        # Collapse near-duplicate locale-variant code results by default
        # (``locales/{en,es,ca,hu}.yml`` -> one representative). Conservative:
        # only recognised locale shapes within a tie window collapse.
        "dedup_locales_default": True,
    }

    # Intent-aware vault ranking weight profiles. Each profile maps
    # a doc_type and (for ADRs) a status to a multiplier applied to the
    # calibrated rerank score. A type or status absent from a profile defaults
    # to 1.0 (the prior leaves it unchanged). Orientation lifts active decisions
    # and grounding and demotes implementation artifacts and inactive ADRs;
    # debug inverts toward exec and audit and stays status-neutral. These are
    # the tunable, inspectable knobs the validation harness sweeps; only the
    # ``orientation`` and ``debug`` profiles ship.
    _INTENT_WEIGHT_PROFILES: ClassVar[dict[str, dict[str, dict[str, float]]]] = {
        "orientation": {
            "type": {
                "adr": 1.0,
                "audit": 1.0,
                "research": 0.85,
                "reference": 0.85,
                "plan": 0.6,
                "exec": 0.4,
            },
            "status": {
                "accepted": 1.0,
                "unknown": 1.0,
                "proposed": 0.6,
                "superseded": 0.3,
                "rejected": 0.3,
                "deprecated": 0.3,
            },
        },
        "debugging": {
            "type": {
                "exec": 1.0,
                "audit": 0.9,
                "plan": 0.7,
                "research": 0.6,
                "reference": 0.6,
                "adr": 0.6,
            },
            "status": {},
        },
    }

    @property
    def intent_weight_profiles(self) -> dict[str, dict[str, dict[str, float]]]:
        """Return the intent-aware ranking weight profiles (read-only view)."""
        return self._INTENT_WEIGHT_PROFILES

    @staticmethod
    def _parse_domain_set(raw: object) -> frozenset[str]:
        """Parse a comma-separated domain string into a validated set.

        Unknown labels are dropped (a typo cannot silently widen the noise
        policy); ``prod`` is never a noise domain and is dropped if listed.
        """
        from .._domain import NOISE_DOMAINS

        if not isinstance(raw, str):
            return frozenset()
        return frozenset(comma_separated(raw)) & NOISE_DOMAINS

    @property
    def code_noise_hide_domains(self) -> frozenset[str]:
        """Domains dropped from code results by default (reversible per call)."""
        return self._parse_domain_set(
            self._resolve_rag_default("code_noise_hide_domains")
        )

    @property
    def code_noise_demote_domains(self) -> frozenset[str]:
        """Domains demoted (not hidden) in code results by default.

        A domain listed in both sets is hidden, not merely demoted - hide wins -
        so the two sets never double-act on one result.
        """
        demote = self._parse_domain_set(
            self._resolve_rag_default("code_noise_demote_domains")
        )
        return demote - self.code_noise_hide_domains

    def __init__(
        self,
        base: BaseConfig,
        rag_overrides: dict[str, Any] | None = None,
    ) -> None:
        """Initialise the wrapper around an existing config.

        Args:
            base: The base ``VaultSpecConfig`` to wrap.
            rag_overrides: Optional CLI-supplied values for RAG settings keys.

        Returns:
            None.

        Raises:
            ValueError: If any setting is malformed or out of range. Raising
                here means a daemon refuses to start on a bad value instead of
                failing later, mid-flight, on the first read of that knob.
        """
        self._base = base
        self._rag_overrides = {
            key: value
            for key, value in (rag_overrides or {}).items()
            if key in self._RAG_DEFAULTS
        }
        self._validate_settings()

    # Settings whose only constraint is a range resolve through the generic
    # path and declare that range in ``SETTING_BOUNDS``. The properties below
    # exist only where a value is constrained by ANOTHER setting, which a
    # per-key range cannot express.

    def _ordered_bounds[T: (int, float)](
        self,
        lower_key: str,
        upper_key: str,
        *,
        convert: Callable[[Any], T],
        lower_label: str,
        upper_label: str,
    ) -> tuple[T, T]:
        """Resolve a lower/upper setting pair, refusing an inverted one.

        Four settings pairs validated themselves with the same nine lines,
        differing only in the two keys, the numeric type, and the two words
        naming each end in the error. The message is assembled to the same
        shape those four produced, so an operator's existing failure text is
        unchanged.
        """
        lower = convert(self._resolve_rag_default(lower_key))
        upper = convert(self._resolve_rag_default(upper_key))
        if upper < lower:
            msg = (
                f"{upper_key} must be greater than or equal to {lower_key}, "
                f"got {upper_label}={upper}, {lower_label}={lower}"
            )
            raise ValueError(msg)
        return lower, upper

    def _store_write_retry_bounds(self) -> tuple[float, float]:
        return self._ordered_bounds(
            "store_write_retry_base_seconds",
            "store_write_retry_max_seconds",
            convert=float,
            lower_label="base",
            upper_label="maximum",
        )

    @property
    def effective_qdrant_url(self) -> str:
        """Return the Qdrant base URL to talk to, configured or defaulted.

        Server mode sets ``qdrant_url``; otherwise the managed child is on
        loopback at ``qdrant_port``. Four callers spelled this fallback
        themselves and a fifth spelled a variant of it, so "which Qdrant" was
        answered five times in four modules - and a caller that forgot the
        fallback would silently address an empty URL.
        """
        return str(self.qdrant_url or "") or f"http://127.0.0.1:{self.qdrant_port}"

    @property
    def qdrant_operator_binary(self) -> OperatorBinary | None:
        """Return the operator-supplied Qdrant binary and its declared digest.

        The path and the digest are two halves of one setting, and this is
        the one place the pairing is enforced. A path alone would be a binary
        run with nothing to check it against; a digest alone checks nothing.
        Either is refused, in one message that names both variables and says
        how to produce the digest, because the operator who meets it has
        usually set the path long ago and is seeing the second variable for
        the first time.

        The check runs at construction with every other unusable setting, and
        again on each read: settings resolve from the live environment, so a
        read is the only point that can vouch for the pair it returns.

        Returns:
            The path and its digest when both are set; ``None`` when neither
            is, which selects the managed install.

        Raises:
            OperatorBinaryPairError: If exactly one of the two is set.
            ValueError: If the digest is set and is not a digest.
        """
        return self._operator_binary(
            "qdrant_binary", EnvVar.QDRANT_BINARY, EnvVar.QDRANT_BINARY_SHA256
        )

    @property
    def monitor_operator_binary(self) -> OperatorBinary | None:
        """Return the operator-supplied monitor executable and its digest.

        Exists for an operator running a build of their own. It is never
        required and is never suggested by anything: an installation obtains
        and verifies its own monitor without it. Enforced as the Qdrant pair
        is, by the same code and under the same rules.

        Returns:
            The path and its digest when both are set; ``None`` when neither
            is, which selects the monitor this release provides.

        Raises:
            OperatorBinaryPairError: If exactly one of the two is set.
            ValueError: If the digest is set and is not a digest.
        """
        return self._operator_binary(
            "monitor_binary", EnvVar.MONITOR_BINARY, EnvVar.MONITOR_BINARY_SHA256
        )

    def _operator_binary(
        self, key: str, path_var: EnvVar, digest_var: EnvVar
    ) -> OperatorBinary | None:
        """Read one operator binary pair, refusing either half on its own.

        One implementation for every executable an operator may supply, so
        the refusal an operator meets does not depend on which one they set.
        The message names both variables and says how to produce the digest,
        because whoever meets it has usually set the path long ago and is
        seeing the second variable for the first time.

        Args:
            key: The settings key of the path half; the digest half is that
                key with ``_sha256``.
            path_var: The variable naming the file.
            digest_var: The variable declaring its digest.

        Raises:
            OperatorBinaryPairError: If exactly one of the two is set.
            ValueError: If the digest is set and is not a digest.
        """
        path = self._resolve_rag_default(key)
        digest = self._resolve_rag_default(f"{key}_sha256")
        if path is None and digest is None:
            return None
        named = path_var.value
        declared = digest_var.value
        together = f"{named} and {declared} must be set together: "
        if digest is None:
            raise OperatorBinaryPairError(
                f"{together}{named} names an executable but {declared} does "
                "not declare its SHA256, and an executable is never run "
                f"unverified. Set {declared} to the digest printed by "
                "'Get-FileHash -Algorithm SHA256 <path>' on Windows, or "
                "'sha256sum <path>' or 'shasum -a 256 <path>' elsewhere; or "
                f"unset {named} to use the managed install."
            )
        if path is None:
            raise OperatorBinaryPairError(
                f"{together}{declared} declares a SHA256 but {named} names no "
                f"executable for it to verify. Set {named} to the absolute "
                f"path of that executable, or unset {declared} to use the "
                "managed install."
            )
        return OperatorBinary(path=str(path), sha256=str(digest))

    @property
    def hf_cache_location(self) -> str:
        """Return where Hugging Face keeps its model cache, for reporting.

        ``HF_HOME`` is the library's own switch; this only reports where the
        cache WILL be, so the operator can see it in the daemon log and in the
        embedding load. The default is Hugging Face's, restated here because
        the library does not expose it - which is exactly why two modules had
        it typed out separately.
        """
        import os

        return os.environ.get(EnvVar.HF_HOME.value, "~/.cache/huggingface")

    @property
    def store_write_retry_base_seconds(self) -> float:
        """Return the initial store-write retry delay, never above the maximum."""
        return self._store_write_retry_bounds()[0]

    @property
    def store_write_retry_max_seconds(self) -> float:
        """Return the maximum store-write retry delay, never below the base."""
        return self._store_write_retry_bounds()[1]

    def _index_chunk_bounds(self) -> tuple[int, int]:
        return self._ordered_bounds(
            "index_segment_max_chunks",
            "index_queue_max_chunks",
            convert=int,
            lower_label="segment",
            upper_label="queue",
        )

    def _index_byte_bounds(self) -> tuple[int, int]:
        return self._ordered_bounds(
            "index_segment_max_bytes",
            "index_queue_max_bytes",
            convert=int,
            lower_label="segment",
            upper_label="queue",
        )

    @property
    def index_segment_max_chunks(self) -> int:
        """Return the chunk bound for one durable file segment."""
        return self._index_chunk_bounds()[0]

    @property
    def index_queue_max_chunks(self) -> int:
        """Return the queue chunk budget, never smaller than one segment."""
        return self._index_chunk_bounds()[1]

    @property
    def index_segment_max_bytes(self) -> int:
        """Return the byte bound for one durable file segment."""
        return self._index_byte_bounds()[0]

    @property
    def index_queue_max_bytes(self) -> int:
        """Return the queue byte budget, never smaller than one segment."""
        return self._index_byte_bounds()[1]

    @property
    def document_chunk_overlap_chars(self) -> int:
        """Return the overlap carried across document chunk bounds.

        Kept off the generic path because the ceiling is not a fixed number
        but the derived chunk budget, itself the product of two other
        settings: an overlap at or above it would consume a whole chunk and
        never advance the split. A per-key range cannot express that.
        """
        overlap = int(self._resolve_rag_default("document_chunk_overlap_chars"))
        budget = self.document_chunk_chars
        if overlap >= budget:
            msg = (
                "document_chunk_overlap_chars must be smaller than the derived "
                f"document chunk budget, got overlap={overlap}, "
                f"budget={budget}"
            )
            raise ValueError(msg)
        return overlap

    @property
    def document_chunk_chars(self) -> int:
        """Return the document split budget derived from the model window.

        The budget is the dense model's token window multiplied by the
        declared chars-per-token ratio, never a hardcoded character count,
        so it tracks a model change instead of silently drifting. Derived,
        not configured: it has no default and no environment variable of its
        own, only the two settings it multiplies.
        """
        return int(self.embedding_max_seq_length) * int(
            self.document_chunk_chars_per_token
        )

    def _watch_retry_bounds(self) -> tuple[float, float]:
        return self._ordered_bounds(
            "watch_retry_base_seconds",
            "watch_retry_max_seconds",
            convert=float,
            lower_label="base",
            upper_label="maximum",
        )

    @property
    def watch_retry_base_seconds(self) -> float:
        """Return the initial watcher retry delay, never above the maximum."""
        return self._watch_retry_bounds()[0]

    @property
    def watch_retry_max_seconds(self) -> float:
        """Return the maximum watcher retry delay, never below the base."""
        return self._watch_retry_bounds()[1]

    def _explicit_rag_setting(self, name: str) -> bool:
        """Return whether an override source explicitly supplies *name*."""
        if name in self._rag_overrides:
            return True
        env_key = ENV_OVERRIDE_MAP.get(name)
        return env_key is not None and env_value(entry(env_key)) is not None

    def _legacy_watcher_value(
        self,
        name: str,
        legacy_name: str,
        *,
        scale: float = 1.0,
    ) -> float:
        """Resolve an adaptive value, honoring an explicit legacy input."""
        if not self._explicit_rag_setting(name) and self._explicit_rag_setting(
            legacy_name
        ):
            return float(self._resolve_rag_default(legacy_name)) * scale
        return float(self._resolve_rag_default(name))

    def _watch_coalesce_bounds(self) -> tuple[float, float]:
        legacy_scale = 0.001
        lower = self._legacy_watcher_value(
            "watch_coalesce_min_seconds", "watch_debounce_ms", scale=legacy_scale
        )
        upper = self._legacy_watcher_value(
            "watch_coalesce_max_seconds", "watch_debounce_ms", scale=legacy_scale
        )
        if upper < lower:
            msg = (
                "watch_coalesce_max_seconds must be greater than or equal to "
                "watch_coalesce_min_seconds, "
                f"got maximum={upper}, minimum={lower}"
            )
            raise ValueError(msg)
        return lower, upper

    @property
    def watch_coalesce_min_seconds(self) -> float:
        """Return the adaptive coalescing floor or mapped legacy debounce."""
        return self._watch_coalesce_bounds()[0]

    @property
    def watch_coalesce_max_seconds(self) -> float:
        """Return the adaptive coalescing ceiling or mapped legacy debounce."""
        return self._watch_coalesce_bounds()[1]

    @property
    def watch_cooling_max_seconds(self) -> float:
        """Return the cooling ceiling or an explicitly supplied old cooldown."""
        return self._legacy_watcher_value(
            "watch_cooling_max_seconds", "watch_cooldown_s"
        )

    def _watch_policy_relations(self) -> None:
        coalesce_max = self.watch_coalesce_max_seconds
        cooling_max = self.watch_cooling_max_seconds
        freshness = float(self._resolve_rag_default("watch_maximum_freshness_seconds"))
        reevaluation = float(
            self._resolve_rag_default("watch_measurement_reevaluation_seconds")
        )
        scope_paths = int(self._resolve_rag_default("watch_scope_max_paths"))
        batch_paths = int(self._resolve_rag_default("watch_batch_path_limit"))
        delays = {
            "watch_coalesce_max_seconds": coalesce_max,
            "watch_cooling_max_seconds": cooling_max,
            "watch_measurement_reevaluation_seconds": reevaluation,
        }
        too_long = [name for name, value in delays.items() if value > freshness]
        if too_long:
            msg = (
                "watch_maximum_freshness_seconds must be greater than or equal to "
                f"{', '.join(too_long)}, got freshness={freshness}"
            )
            raise ValueError(msg)
        if batch_paths > scope_paths:
            msg = (
                "watch_batch_path_limit must be less than or equal to "
                "watch_scope_max_paths, "
                f"got batch={batch_paths}, scope={scope_paths}"
            )
            raise ValueError(msg)

    def _coerce_env(self, name: str, raw: str, source: EnvVar) -> object:
        """Parse an environment string into the settings key's declared type.

        Args:
            name: The settings key being resolved.
            raw: The raw environment value.
            source: The environment variable it was read from.

        Returns:
            The parsed value.

        Raises:
            ValueError: If *raw* does not parse as the key's type.
        """
        default = self._RAG_DEFAULTS[name]
        if isinstance(default, bool):
            flag = parse_bool(raw)
            if flag is None:
                raise setting_rejection(name, BOOL_SHAPE, raw, source)
            return flag
        bound = SETTING_BOUNDS.get(name)
        if bound is not None:
            try:
                return bound.parse(raw)
            except ValueError:
                raise setting_rejection(name, bound.shape, raw, source) from None
        return raw

    def _raw_rag_setting(self, name: str) -> tuple[object, EnvVar | None]:
        """Resolve *name* through the precedence chain without validating it."""
        # 1. CLI override
        if name in self._rag_overrides:
            return self._rag_overrides[name], None

        # 2. Env var override, read through the registry so the value arrives
        # stripped, a blank one reads as unset for every key regardless of its
        # type, and a scoped name that supplies nothing falls through to the
        # framework name behind it. Blank as unset is what keeps ``VAR="$UNSET"``
        # from repointing a path-like knob at the working directory, and it is
        # now the same rule for a number and a flag rather than a carve-out for
        # strings alone.
        env_key = ENV_OVERRIDE_MAP.get(name)
        if env_key is not None:
            env_val = env_value(entry(env_key))
            if env_val is not None:
                return self._coerce_env(name, env_val, env_key), env_key

        # 3. Persisted runtime selection (local_only only). When
        # ``install --local-only`` wrote the marker, a later
        # ``server start`` with no flag and no env honours it. Precedence
        # is explicit env/flag (above) > persisted config (here) >
        # module default (below), so an operator who re-passes the flag or
        # sets the env always overrides the persisted choice.
        if name == "local_only":
            persisted = read_persisted_local_only()
            if persisted is not None:
                return persisted, None

        # 4. Default
        return self._RAG_DEFAULTS[name], None

    def _resolve_rag_default(self, name: str) -> Any:
        value, source = self._raw_rag_setting(name)
        return checked_setting(name, value, source)

    def _validate_settings(self) -> None:
        """Reject every unusable setting at construction, all of them at once.

        Reporting the whole list beats failing on the first: an operator
        editing a deployment environment fixes one round of mistakes, not one
        mistake per restart. Only keys that declare a constraint are swept -
        a free-form path or model name has nothing to check - plus the
        cross-setting relations no per-key range can express.

        Raises:
            ValueError: If any setting is malformed or out of range.
        """
        problems: dict[str, ValueError] = {}

        def record(exc: ValueError) -> None:
            # The relation checks re-resolve keys the sweep already visited, so
            # one bad value can surface twice. Report it once.
            problems.setdefault(str(exc), exc)

        keys = [
            *SETTING_BOUNDS,
            *(
                key
                for key, default in self._RAG_DEFAULTS.items()
                if isinstance(default, bool)
            ),
        ]
        for key in keys:
            try:
                self._resolve_rag_default(key)
            except ValueError as exc:
                record(exc)
        relations = (
            self._store_write_retry_bounds,
            self._index_chunk_bounds,
            self._index_byte_bounds,
            self._watch_retry_bounds,
            self._watch_policy_relations,
            lambda: self.document_chunk_overlap_chars,
            lambda: self.qdrant_operator_binary,
            lambda: self.monitor_operator_binary,
            # The kill switch carries no settings key of its own, so the
            # per-key sweep above never reaches it. Resolving it here is what
            # puts a mistyped switch in the same collective report as every
            # other unusable value instead of surfacing it on the first
            # document a run tries to preprocess.
            lambda: self.preprocess_mode,
        )
        for relation in relations:
            try:
                relation()
            except ValueError as exc:
                record(exc)

        if not problems:
            return
        if len(problems) == 1:
            # The refusal itself, not a copy of its text: a caller that
            # handles one kind of refusal apart from the rest tells them
            # apart by type, and a copy would be a plain ValueError.
            raise next(iter(problems.values()))
        listed = "\n".join(f"  - {problem}" for problem in problems)
        raise ValueError(f"{len(problems)} unusable settings:\n{listed}")

    def effective_server_mode(self) -> bool:
        """Return whether the supervised server backend is in effect.

        The supervised Qdrant server is the assumed backend
        (``qdrant_server`` defaults true), and ``local_only`` is the
        first-class opt-out that always wins: effective server mode is
        ``qdrant_server and not local_only``. Callers selecting the
        store backend MUST consult this rather than reading
        ``qdrant_server`` directly, so the local-only escape hatch is
        honoured at every selection point.

        Returns:
            ``True`` when the resident service should supervise the
            Qdrant child and route stores at it; ``False`` when the
            per-project on-disk store should be used.
        """
        return bool(self.qdrant_server) and not bool(self.local_only)

    @property
    def log_level(self) -> str:
        """Resolve the log-level name through the one validated, chained ladder.

        Delegates to core's ``resolve_log_level`` over the same
        ``EnvVar.LOG_LEVEL`` registry entry ``configure_logging`` reads,
        instead of the generic settings-override chain. That generic chain
        validates nothing for a free-form string key, so a mistyped level
        would otherwise reach this attribute unrefused while the process it
        actually configures refuses to start over that exact same value -
        two declarations of one concept, silently disagreeing. An explicit
        CLI-supplied override (mirroring every other settings key's
        precedence) still outranks the chain.

        Returns:
            The resolved, canonical (upper-case) level name.

        Raises:
            ConfigurationError: If the configured value names no recognised
                level.
        """
        if "log_level" in self._rag_overrides:
            return str(self._rag_overrides["log_level"])
        return resolve_log_level(
            variable=entry(EnvVar.LOG_LEVEL),
            default=str(self._RAG_DEFAULTS["log_level"]),
        )

    @property
    def preprocess_mode(self) -> PreprocessMode:
        """Resolve the two-state document-preprocessing mode.

        Kept off the generic override map because this is a transform, not an
        override. ``VAULTSPEC_RAG_PREPROCESS`` is a kill switch: its value is
        not the setting's value, and it has to beat a CLI override that the
        generic path deliberately ranks ABOVE the environment - an operator
        must always be able to silence a root's rules. Reading it live also
        lets a flag forwarded into the daemon environment take effect without
        rebuilding the config. Resolution is:

        - a false word forces ``off``, beating everything;
        - a true word, blank or unset leaves the decision below it;
        - otherwise the CLI override, then the module default (``default``,
          on).

        It is a boolean because every other switch in the framework is, and a
        switch that honoured only one of the eight words operators actually
        type is a switch that silently ignores seven of them: ``=0`` and
        ``=false`` used to leave preprocessing running.

        An unrecognised configured mode degrades to ``default`` with a warning
        instead of being rejected, the one place this module bends its own
        rule. Rejecting there would refuse to start the daemon over a knob
        whose safe reading is the shipped one, and the degrade is announced
        rather than silent. The switch itself gets no such latitude: a word it
        does not recognise is refused with the rest of the unusable settings,
        because guessing which way an operator meant a kill switch is the
        guess that matters most.

        Returns:
            One of ``"default"`` or ``"off"``.

        Raises:
            ValueError: If the kill switch carries a word the shared boolean
                vocabulary does not recognise.
        """
        switch_raw = env_value(entry(EnvVar.PREPROCESS))
        if switch_raw is not None:
            switch = parse_bool(switch_raw)
            if switch is None:
                raise setting_rejection(
                    "preprocess_mode", BOOL_SHAPE, switch_raw, EnvVar.PREPROCESS
                )
            if not switch:
                return "off"
        configured = str(self._resolve_rag_default("preprocess_mode"))
        if configured not in VALID_PREPROCESS_MODES:
            logger.warning(
                "unrecognised preprocess_mode %r; falling back to 'default'",
                configured,
            )
            return "default"
        return cast("PreprocessMode", configured)

    # Declared types for every RAG setting ``__getattr__`` resolves below.
    # A bare annotation creates no instance attribute - ``__getattr__`` is
    # still the sole runtime source of every one of these values, unchanged -
    # but it gives the type checker a declared member to resolve the read
    # against, so `cfg.qdrant_port` types as ``int`` instead of ``Any``
    # without a property method body per key. The type of every entry here
    # is not a guess: it is exactly what ``checked_setting``/``_resolve_rag_default``
    # already narrows the value to, via ``SETTING_BOUNDS`` (numeric and
    # choice bounds) or the declared-bool defaults in ``_RAG_DEFAULTS``
    # itself; a key with neither stays the type of its shipped default.
    # Settings covered by an explicit ``@property`` above are intentionally
    # absent - that property's own return annotation already types their
    # reads, and a second declaration here would be a second, driftable
    # source of truth for the same key.
    qdrant_url: str | None
    qdrant_api_key: str | None
    qdrant_quantization: str | None
    qdrant_server: bool
    local_only: bool
    qdrant_port: int
    qdrant_binary: str | None
    qdrant_binary_sha256: str | None
    monitor_binary: str | None
    monitor_binary_sha256: str | None
    qdrant_storage_dir: str
    qdrant_auto_provision: bool
    qdrant_release_base_url: str
    qdrant_download_hosts: frozenset[str]
    monitor_release_base_url: str
    monitor_download_hosts: frozenset[str]
    storage_autoprune: bool
    storage_autoprune_interval_minutes: float
    storage_autoprune_grace_hours: float
    storage_autoprune_grace_hours_data: float
    storage_autoprune_grace_hours_ephemeral: float
    storage_autoprune_archive_retention_days: float
    storage_autoprune_archive_max_gb: float
    storage_autoprune_max_per_cycle: int
    storage_autoprune_ephemeral_idle_hours: float
    integrity_auto_repair: bool
    storage_reconcile: bool
    storage_reconcile_max_per_cycle: int
    storage_reconcile_budget_seconds: float
    data_dir: str
    qdrant_dir: str
    status_dir: str
    log_file: str
    graph_ttl_seconds: float
    embedding_batch_size: int
    embedding_encode_batch_size: int
    max_embed_chars: int
    embedding_max_seq_length: int
    index_chunk_workers: int
    embedding_code_encode_batch_size: int
    embedding_document_encode_batch_size: int
    embedding_encode_token_budget: int
    embedding_sparse_encode_token_budget: int
    embedding_encode_chars_per_token: int
    index_cache_flush_slices: int
    vault_cache_flush_slices: int
    document_cache_flush_slices: int
    index_parallel_min_bytes: int
    dense_backend: str
    dense_onnx_file: str
    embedding_model: str
    embedding_dimension: int
    sparse_enabled: bool
    sparse_model: str
    reranker_enabled: bool
    reranker_model: str
    embedding_model_revision: str | None
    reranker_model_revision: str | None
    hf_endpoint: str
    model_fetch_deadline_seconds: float
    reranker_batch_size: int
    reranker_max_length: int
    vault_chunk_chars: int
    vault_intent_default: str
    vault_intent_ranking_enabled: bool
    vault_intent_type_cap: int
    search_concurrency: int
    index_job_concurrency: int
    index_reuse_enabled: bool
    mcp_port: int
    service_idle_ttl_seconds: int
    service_prewarm: bool
    service_max_projects: int
    service_search_timeout_seconds: float
    search_freshness_wait_max_seconds: float
    service_admin_timeout_seconds: float
    service_reindex_timeout_seconds: float
    service_pause_drain_timeout_seconds: float
    qdrant_ready_timeout_seconds: float
    qdrant_collection_load_concurrency: int
    managed_log_max_bytes: int
    managed_log_backup_count: int
    job_max_nonterminal: int
    job_shutdown_timeout_seconds: float
    store_operation_timeout_seconds: float
    store_write_retry_attempts: int
    index_no_progress_timeout_seconds: float
    watch_retry_jitter_fraction: float
    watch_circuit_failure_threshold: int
    index_rss_ceiling_mib: float
    index_cuda_ceiling_mib: float
    index_cuda_headroom_mib: float
    index_cuda_allocator_fraction: float
    gpu_admission_floor_mib: int
    index_support_profile: str
    watch_enabled: bool
    watch_debounce_ms: int
    watch_cooldown_s: float
    watch_maximum_freshness_seconds: float
    watch_measurement_reevaluation_seconds: float
    watch_batch_path_limit: int
    watch_scope_max_paths: int
    watch_scope_max_bytes: int
    preprocess_max_emitted_bytes: int
    document_chunk_chars_per_token: int
    html_strip: bool
    code_noise_demote_penalty: float
    dedup_locales_default: bool

    # The one base-``VaultSpecConfig`` field the RAG package actually reads
    # through ``get_config()`` (the rest of that dataclass's fields are
    # never accessed off the wrapper). Declared for the same reason as the
    # RAG keys above - ``__getattr__`` still does the delegating.
    docs_dir: str

    def __getattr__(self, name: str) -> Any:
        """Return a config attribute, checking env overrides then defaults.

        Resolution order for known RAG keys:
        1. CLI override (stored via ``overrides`` dict at construction)
        2. Environment variable (via ``ENV_OVERRIDE_MAP``)
        3. The persisted local-only marker (``local_only`` only)
        4. ``_RAG_DEFAULTS`` fallback

        A name that is not a known RAG key delegates to the base config
        instead, unconditionally - the fallback below.

        Whichever source wins, the value is coerced and range-checked before it
        is returned, so no access path can hand back an unvalidated setting.

        Args:
            name: The attribute name to look up.

        Returns:
            The resolved attribute value.

        Raises:
            AttributeError: If *name* is not a RAG default and is
                also missing from the base config.
            ValueError: If the resolved value is malformed or out of range.
        """
        # The two halves of the operator binary are read through the pair, so
        # no read of either key can hand back a path whose digest is missing.
        # The generic resolution below would, for a configuration built
        # before the environment changed.
        through = _OPERATOR_BINARY_HALVES.get(name)
        if through is not None:
            pair_name, half = through
            pair = cast("OperatorBinary | None", getattr(self, pair_name))
            return None if pair is None else pair[half]

        if name in self._RAG_DEFAULTS:
            return self._resolve_rag_default(name)

        return getattr(self._base, name)

    @classmethod
    def from_environment(
        cls,
        overrides: dict[str, Any] | None = None,
    ) -> VaultSpecConfigWrapper:
        """Create a wrapped config from the current environment.

        Args:
            overrides: Optional key/value pairs that override
                environment-derived settings.

        Returns:
            A new ``VaultSpecConfigWrapper`` instance.
        """
        base = get_base_config(overrides)
        return cls(base, overrides)


_cached_config: VaultSpecConfigWrapper | None = None


def rag_default(key: str) -> Any:
    """Return the shipped default for *key*, ignoring env and CLI overrides.

    The settings defaults are the one home for these values. Call sites that
    need the fallback for a leniently-parsed setting read it from here rather
    than restating the number, so a default can never drift between the
    settings object and the module that consumes it.

    Args:
        key: A ``_RAG_DEFAULTS`` settings key.

    Returns:
        The shipped default value for that key.

    Raises:
        KeyError: When *key* is not a known settings key.
    """
    return VaultSpecConfigWrapper._RAG_DEFAULTS[key]  # pyright: ignore[reportPrivateUsage]


def get_config(
    overrides: dict[str, Any] | None = None,
) -> VaultSpecConfigWrapper:
    """Return a cached ``VaultSpecConfigWrapper`` singleton.

    When called without *overrides*, returns the existing cached
    instance (creating one if necessary).  When called with
    *overrides*, replaces the cached instance with a freshly
    built config that incorporates the given overrides.

    Args:
        overrides: Optional key/value pairs forwarded to
            ``get_base_config()`` to override environment defaults.

    Returns:
        The cached ``VaultSpecConfigWrapper`` instance.
    """
    global _cached_config
    if overrides is not None:
        base = get_base_config(overrides)
        _cached_config = VaultSpecConfigWrapper(base, overrides)
        return _cached_config
    if _cached_config is None:
        base = get_base_config()
        _cached_config = VaultSpecConfigWrapper(base)
    return _cached_config


def collect_environment_problems(
    cli_overrides: dict[str, Any] | None = None,
) -> list[str]:
    """Return every reason this process's environment or settings are unusable.

    Every process kind that reads rag's configuration - the CLI, the stdio
    MCP transport, and the HTTP daemon - shares one refusal contract: a bad
    product-owned value stops the process before it does anything else, and
    every problem is reported together rather than one refusal per run. This
    is the one place that contract is checked, so a process kind that forgot
    to call it is the only way to drift from it.

    Three sources are asked. The framework variables this package honours
    (and the level name, which is otherwise read only where it is used and
    would refuse a command or a daemon startup halfway through its own
    output); the session's own unattended marker, which every prompt this
    package might issue consults and would otherwise surface its typo at the
    moment a question was about to be asked; and this package's own settings.

    The settings check constructs a wrapper directly through
    :meth:`VaultSpecConfigWrapper.from_environment` rather than populating
    the cached :func:`get_config` singleton, so a validation probe run before
    a workspace root is resolved can never leave a config built against the
    wrong root cached for a later, unrelated ``get_config()`` call to read.

    Args:
        cli_overrides: The settings this invocation named on the command
            line, so the report describes the configuration about to be
            built rather than a different one. ``None`` for a process kind
            (the daemon, the stdio server) with no CLI overrides of its own.

    Returns:
        Every problem found, one string per problem, ready to print one per
        line; empty when the environment and settings are all usable.
    """
    from vaultspec_core.config import (
        ConfigurationError,
        check_environment,
        unattended_declared,
    )

    from ._registry import PACKAGE as REGISTRY_PACKAGE

    problems: list[str] = []
    try:
        check_environment(package=REGISTRY_PACKAGE)
    except ConfigurationError as refusal:
        problems.append(str(refusal))
    try:
        unattended_declared()
    except ConfigurationError as refusal:
        problems.append(str(refusal))
    try:
        VaultSpecConfigWrapper.from_environment(cli_overrides)
    except ValueError as refusal:
        problems.append(str(refusal))
    return problems


def publish_model_hub_endpoint() -> None:
    """Export the configured model hub endpoint to the hub client's variable.

    The hub client reads ``HF_ENDPOINT`` once, when it is first imported, and
    builds its download URLs from that reading. A setting consulted at
    download time would therefore arrive too late to move anything, so the
    configured endpoint is written into the process environment instead, and
    this has to run before anything imports the client. Every process kind
    calls it at entry, straight after the shared startup refusal has vouched
    for the value.

    Precedence, highest first: this package's own variable; the operator's
    own ``HF_ENDPOINT``; the client's built-in default. Nothing is written
    unless this package's variable is set, so an operator who configures the
    client directly keeps exactly the behaviour the client gives them, and
    that value stays the client's to judge. A child process inherits the
    export with the rest of the environment.

    Raises:
        ValueError: If the configured endpoint is unusable. The startup
            refusal reports that first; this is reached only by a caller
            that skipped it.
    """
    import os

    if env_value(entry(EnvVar.RAG_HF_ENDPOINT)) is None:
        return
    # A throwaway settings object, for the same reason the refusal builds
    # one: this runs before a workspace root is resolved, and must not leave
    # a configuration built against the wrong root cached for a later reader.
    endpoint = VaultSpecConfigWrapper.from_environment().hf_endpoint
    os.environ[EnvVar.HF_ENDPOINT.value] = endpoint


# Every numeric setting must declare its admissible range, and every declared
# range must belong to a real setting. Checked at import so a new knob cannot
# land without a range - the omission that let a negative TTL and a zero batch
# size through - and so a renamed key cannot leave an orphaned entry behind.
_all_defaults: dict[str, object] = VaultSpecConfigWrapper._RAG_DEFAULTS  # pyright: ignore[reportPrivateUsage]
_unbounded_numeric = sorted(
    key
    for key, value in _all_defaults.items()
    if isinstance(value, (int, float))
    and not isinstance(value, bool)
    and key not in SETTING_BOUNDS
)
if _unbounded_numeric:
    raise RuntimeError(
        "numeric settings declare no admissible range: " + ", ".join(_unbounded_numeric)
    )
_orphaned_bounds = sorted(set(SETTING_BOUNDS) - set(_all_defaults))
if _orphaned_bounds:
    raise RuntimeError(
        "bounds declared for unknown settings: " + ", ".join(_orphaned_bounds)
    )

# Every RAG setting must have a declared read type - either the class
# annotation block above ``__getattr__`` or a shadowing ``@property`` -
# so a read never silently regresses to ``Any``. Checked at import for the
# same reason as the two checks above: the omission is invisible at every
# other gate (ruff, ty, a green ``basedpyright`` run on the day the key was
# added) and only shows up as a widening Any surface far from its cause.
_declared_types = set(vars(VaultSpecConfigWrapper).get("__annotations__", {}))
_declared_properties = {
    name
    for name, value in vars(VaultSpecConfigWrapper).items()
    if isinstance(value, property)
}
_undeclared_settings = sorted(
    set(_all_defaults) - _declared_types - _declared_properties
)
if _undeclared_settings:
    raise RuntimeError(
        "settings have no declared read type (add a class annotation or an "
        "explicit @property): " + ", ".join(_undeclared_settings)
    )


def _model_repo(label: str, repo: str, configured_revision: str | None) -> ModelRepo:
    """Resolve the commit one model is used at, and whether digests cover it.

    A commit the operator configured wins. Without one, a default repository
    uses the commit compiled into this package and any other repository uses
    none. Either way the model is pinned only when file digests are committed
    for exactly that repository at exactly that commit, so a default model
    moved to another commit by configuration is not pinned.
    """
    revision = configured_revision or committed_revision(repo)
    return ModelRepo(
        label=label,
        repo=repo,
        revision=revision,
        pinned=committed_manifest(repo, revision) is not None,
    )


def dense_model_repo(model_name: str | None = None) -> ModelRepo:
    """Return the dense embedding model to fetch and load.

    Args:
        model_name: A repository named by the caller in place of the
            configured one. The configured commit belongs to the configured
            repository, so it is not applied to a different one.
    """
    cfg = get_config()
    configured = str(cfg.embedding_model)
    repo = model_name or configured
    revision = cfg.embedding_model_revision if repo == configured else None
    return _model_repo("Dense (Qwen3)", repo, revision)


def sparse_model_repo() -> ModelRepo:
    """Return the sparse model to fetch and load.

    No configured commit is consulted, because there is no setting for one:
    this model's repository ships the code that builds it, so its commit is
    part of what was reviewed and not something the environment may move.
    """
    return _model_repo("Sparse (SPARSEUP)", str(get_config().sparse_model), None)


def reranker_model_repo() -> ModelRepo:
    """Return the reranker model to fetch and load."""
    cfg = get_config()
    return _model_repo(
        "Reranker (CrossEncoder)",
        str(cfg.reranker_model),
        cfg.reranker_model_revision,
    )


def configured_model_repos() -> tuple[ModelRepo, ...]:
    """Return every model this build needs, with the commit each is used at.

    Sparse (SPARSEUP) is omitted when ``sparse_enabled`` is false: a dense-only
    configuration never loads the sparse encoder, so provisioning, warmup, and
    readiness must not require its cached files either.
    """
    repos = [dense_model_repo()]
    if bool(get_config().sparse_enabled):
        repos.append(sparse_model_repo())
    repos.append(reranker_model_repo())
    return tuple(repos)


def managed_status_dir() -> Path:
    """Return the managed service directory, resolved through the config."""
    return Path(str(get_config().status_dir)).expanduser()
