import { useEffect, useState } from "react";
import { authHeaders, normalizeRootKey } from "./repositories";

export type ServiceRunState =
  "loading" | "running" | "paused" | "starting" | "stopped";

export interface ServiceStatusSnapshot {
  runState: ServiceRunState;
  serving: boolean;
  errorCount: number;
  activeJobsCount?: number | null;
  indexing24h: number | null;
  searches24h: number | null;
  searches24hHasMore: boolean;
  updatedAt: number | null;
  schemaVersion?: number | null;
  nonconformingRoots?: string[];
  quarantinedPrefixes?: string[];
  expectedEmbeddingModel?: string | null;
}

export interface StorageNamespaceSummary {
  prefix: string;
  root: string | null;
  status: string;
  collections: string[];
  points: number | null;
  vaultPoints: number | null;
  codePoints: number | null;
  documentPoints: number | null;
  pointsVerified: boolean;
  footprintBytes: number;
  models: Record<string, string>;
}

export interface StorageSummarySnapshot {
  available: boolean;
  liveAvailable?: boolean;
  totalBytes: number | null;
  byPrefix: Record<string, number>;
  byRoot: Record<string, number>;
  namespaces?: StorageNamespaceSummary[];
  byPrefixDetail?: Record<string, StorageNamespaceSummary>;
  byRootDetail?: Record<string, StorageNamespaceSummary>;
}

export type ServiceControlAction = "start" | "pause" | "resume" | "restart";

const INITIAL_STATUS: ServiceStatusSnapshot = {
  runState: "loading",
  serving: false,
  errorCount: 0,
  indexing24h: null,
  searches24h: null,
  searches24hHasMore: false,
  updatedAt: null,
  schemaVersion: null,
  nonconformingRoots: [],
  quarantinedPrefixes: [],
  expectedEmbeddingModel: null,
};

interface RawHealth {
  status?: string;
  models_loaded?: boolean;
  schema_version?: number;
  degradations?: unknown[];
  nonconforming?: unknown[];
  features?: {
    embedding_model?: string | null;
  };
  jobs?: {
    failing?: { total?: number };
  };
  qdrant?: {
    alive?: boolean;
    quarantined?: unknown[];
  };
  quiesce?: {
    state?: string;
    admissions_open?: boolean;
  };
}

interface RawJobs {
  matched?: number;
  total?: number;
  summary?: {
    active?: number;
  };
  jobs?: Array<{
    state?: string;
    project_root?: string;
  }>;
}

interface RawSearchActivity {
  records?: Array<{ started_at?: number }>;
  has_more?: boolean;
}

interface RawStorageSurvey {
  live_available?: boolean;
  namespaces?: Array<{
    prefix?: string;
    root?: string | null;
    status?: string;
    collections?: unknown[];
    points?: number | null;
    vault_points?: number | null;
    code_points?: number | null;
    document_points?: number | null;
    points_verified?: boolean;
    footprint_bytes?: number;
    models?: Record<string, unknown>;
  }>;
  totals?: {
    total_bytes?: number;
  };
}

async function fetchJson<T>(
  url: string,
  headers: Record<string, string>,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(url, { headers, signal });
  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }
  return (await response.json()) as T;
}

export async function fetchServiceStatus(
  signal?: AbortSignal,
): Promise<ServiceStatusSnapshot> {
  const headers = authHeaders();

  let health: RawHealth;
  try {
    health = await fetchJson<RawHealth>("/api/monitor/health", headers, signal);
  } catch (err) {
    if (signal?.aborted) throw err;
    return {
      runState: "stopped",
      serving: false,
      errorCount: 0,
      indexing24h: null,
      searches24h: null,
      searches24hHasMore: false,
      updatedAt: Date.now(),
    };
  }

  const [jobsResult, searchResult] = await Promise.allSettled([
    fetchJson<RawJobs>("/api/monitor/jobs?limit=1&since=24h", headers, signal),
    fetchJson<RawSearchActivity>(
      "/api/monitor/search-activity?limit=200",
      headers,
      signal,
    ),
  ]);

  const rawStatus = (health.status ?? "").toLowerCase();
  const quiesceState = (health.quiesce?.state ?? "").toLowerCase();

  let runState: ServiceRunState = "running";
  if (
    rawStatus === "paused" ||
    quiesceState === "paused" ||
    quiesceState === "quiesced"
  ) {
    runState = "paused";
  } else if (
    rawStatus === "warming" ||
    rawStatus === "starting" ||
    quiesceState === "warming"
  ) {
    runState = "starting";
  }

  const serving =
    runState === "running" &&
    rawStatus === "ready" &&
    health.models_loaded === true &&
    health.quiesce?.admissions_open !== false;

  const degradations = Array.isArray(health.degradations)
    ? health.degradations.length
    : 0;
  const nonconforming = Array.isArray(health.nonconforming)
    ? health.nonconforming.length
    : 0;
  const failingJobs =
    typeof health.jobs?.failing?.total === "number"
      ? health.jobs.failing.total
      : 0;
  const storageDown = health.qdrant?.alive === false ? 1 : 0;
  const errorCount = degradations + nonconforming + failingJobs + storageDown;

  let activeJobsCount: number | null = null;
  let indexing24h: number | null = null;
  if (jobsResult.status === "fulfilled") {
    const matched = jobsResult.value.matched;
    if (typeof matched === "number") {
      indexing24h = matched;
    }
    const active = jobsResult.value.summary?.active;
    if (typeof active === "number") {
      activeJobsCount = active;
    }
  }

  let searches24h: number | null = null;
  let searches24hHasMore = false;
  if (searchResult.status === "fulfilled") {
    const records = Array.isArray(searchResult.value.records)
      ? searchResult.value.records
      : [];
    const cutoff = Date.now() / 1000 - 86400;
    searches24h = records.filter(
      (record) =>
        typeof record.started_at === "number" && record.started_at >= cutoff,
    ).length;
    searches24hHasMore = Boolean(searchResult.value.has_more);
  }

  const nonconformingRoots: string[] = [];
  if (Array.isArray(health.nonconforming)) {
    for (const entry of health.nonconforming) {
      if (typeof entry !== "string") continue;
      const splitIndex = entry.lastIndexOf(":");
      const rootPart = splitIndex > 0 ? entry.slice(0, splitIndex) : entry;
      if (rootPart) {
        nonconformingRoots.push(normalizeRootKey(rootPart));
      }
    }
  }

  const quarantinedPrefixes: string[] = [];
  if (Array.isArray(health.qdrant?.quarantined)) {
    for (const entry of health.qdrant.quarantined) {
      if (typeof entry !== "string") continue;
      const match = /^(r[0-9a-f]+_)/.exec(entry);
      if (match) {
        quarantinedPrefixes.push(match[1]);
      }
    }
  }

  return {
    runState,
    serving,
    errorCount,
    activeJobsCount,
    indexing24h,
    searches24h,
    searches24hHasMore,
    updatedAt: Date.now(),
    schemaVersion:
      typeof health.schema_version === "number" ? health.schema_version : null,
    nonconformingRoots,
    quarantinedPrefixes,
    expectedEmbeddingModel:
      typeof health.features?.embedding_model === "string"
        ? health.features.embedding_model
        : null,
  };
}

export function useServiceStatus(
  pollMs = 10000,
  refreshTick = 0,
): ServiceStatusSnapshot {
  const [status, setStatus] = useState<ServiceStatusSnapshot>(INITIAL_STATUS);

  useEffect(() => {
    let active = true;
    let controller: AbortController | null = null;

    const poll = () => {
      controller?.abort();
      controller = new AbortController();
      const current = controller;

      fetchServiceStatus(current.signal)
        .then((snapshot) => {
          if (active && !current.signal.aborted) {
            setStatus(snapshot);
          }
        })
        .catch(() => {
          // Ignore aborted polls.
        });
    };

    poll();
    const interval = window.setInterval(poll, pollMs);
    const onHashChange = () => {
      if (window.location.hash.startsWith("#capability=")) {
        poll();
      }
    };
    window.addEventListener("hashchange", onHashChange);

    return () => {
      active = false;
      window.clearInterval(interval);
      window.removeEventListener("hashchange", onHashChange);
      controller?.abort();
    };
  }, [pollMs, refreshTick]);

  return status;
}

export async function fetchStorageSummary(
  signal?: AbortSignal,
  fresh = false,
): Promise<StorageSummarySnapshot> {
  try {
    const query = fresh ? "limit=1000&fresh=true" : "limit=1000";
    const survey = await fetchJson<RawStorageSurvey>(
      `/api/monitor/storage/survey?${query}`,
      authHeaders(),
      signal,
    );
    const byPrefix: Record<string, number> = {};
    const byRoot: Record<string, number> = {};
    const namespaces: StorageNamespaceSummary[] = [];
    const byPrefixDetail: Record<string, StorageNamespaceSummary> = {};
    const byRootDetail: Record<string, StorageNamespaceSummary> = {};

    for (const ns of survey.namespaces ?? []) {
      const bytes =
        typeof ns.footprint_bytes === "number" ? ns.footprint_bytes : 0;
      const prefix = typeof ns.prefix === "string" ? ns.prefix : "";
      const root = typeof ns.root === "string" ? ns.root : null;
      const models: Record<string, string> = {};
      if (ns.models && typeof ns.models === "object") {
        for (const [col, model] of Object.entries(ns.models)) {
          if (typeof model === "string") {
            models[col] = model;
          }
        }
      }
      const collections = Array.isArray(ns.collections)
        ? ns.collections.filter((c): c is string => typeof c === "string")
        : [];
      const summary: StorageNamespaceSummary = {
        prefix,
        root,
        status: typeof ns.status === "string" ? ns.status : "unknown",
        collections,
        points: typeof ns.points === "number" ? ns.points : null,
        vaultPoints:
          typeof ns.vault_points === "number" ? ns.vault_points : null,
        codePoints: typeof ns.code_points === "number" ? ns.code_points : null,
        documentPoints:
          typeof ns.document_points === "number" ? ns.document_points : null,
        pointsVerified: ns.points_verified !== false,
        footprintBytes: bytes,
        models,
      };
      namespaces.push(summary);

      if (prefix) {
        byPrefix[prefix] = bytes;
        byPrefixDetail[prefix] = summary;
      }
      if (root) {
        const key = normalizeRootKey(root);
        byRoot[key] = bytes;
        byRootDetail[key] = summary;
      }
    }
    const totalBytes =
      typeof survey.totals?.total_bytes === "number"
        ? survey.totals.total_bytes
        : Object.values(byPrefix).reduce((sum, item) => sum + item, 0);

    return {
      available: true,
      liveAvailable: survey.live_available !== false,
      totalBytes,
      byPrefix,
      byRoot,
      namespaces,
      byPrefixDetail,
      byRootDetail,
    };
  } catch (err) {
    if (signal?.aborted) throw err;
    return {
      available: false,
      liveAvailable: false,
      totalBytes: null,
      byPrefix: {},
      byRoot: {},
      namespaces: [],
      byPrefixDetail: {},
      byRootDetail: {},
    };
  }
}

export async function fetchActiveJobRoots(
  signal?: AbortSignal,
): Promise<Set<string>> {
  try {
    const payload = await fetchJson<RawJobs>(
      "/api/monitor/jobs?limit=100",
      authHeaders(),
      signal,
    );
    const active = new Set<string>();
    for (const job of payload.jobs ?? []) {
      const state = (job.state ?? "").toLowerCase();
      if (
        (state === "queued" ||
          state === "running" ||
          state === "pausing" ||
          state === "cancelling") &&
        typeof job.project_root === "string" &&
        job.project_root
      ) {
        active.add(normalizeRootKey(job.project_root));
      }
    }
    return active;
  } catch (err) {
    if (signal?.aborted) throw err;
    return new Set();
  }
}

export async function runServiceAction(
  action: ServiceControlAction,
): Promise<{ ok: boolean; message: string }> {
  const endpoint =
    action === "start"
      ? "/api/monitor/lifecycle/start"
      : action === "restart"
        ? "/api/monitor/lifecycle/restart"
        : action === "pause"
          ? "/api/monitor/pause"
          : "/api/monitor/resume";

  const response = await fetch(endpoint, {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify({}),
  });

  let payload: Record<string, unknown> = {};
  try {
    payload = (await response.json()) as Record<string, unknown>;
  } catch {
    // Non-JSON error body.
  }

  const data =
    typeof payload.data === "object" && payload.data !== null
      ? (payload.data as Record<string, unknown>)
      : {};
  const message =
    (typeof payload.message === "string" && payload.message) ||
    (typeof data.message === "string" && data.message) ||
    (response.ok
      ? "Service updated."
      : `Could not ${action} service (${response.status}).`);

  if (!response.ok || payload.ok === false) {
    return { ok: false, message };
  }
  return { ok: true, message };
}
