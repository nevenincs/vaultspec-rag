import { useEffect, useState } from "react";
import { readMonitorCapability } from "./repositories";

export type ServiceRunState =
  "loading" | "running" | "paused" | "starting" | "stopped";

export interface ServiceStatusSnapshot {
  runState: ServiceRunState;
  serving: boolean;
  errorCount: number;
  indexing24h: number | null;
  searches24h: number | null;
  searches24hHasMore: boolean;
  updatedAt: number | null;
}

const INITIAL_STATUS: ServiceStatusSnapshot = {
  runState: "loading",
  serving: false,
  errorCount: 0,
  indexing24h: null,
  searches24h: null,
  searches24hHasMore: false,
  updatedAt: null,
};

interface RawHealth {
  status?: string;
  models_loaded?: boolean;
  degradations?: unknown[];
  nonconforming?: unknown[];
  jobs?: {
    failing?: { total?: number };
  };
  qdrant?: {
    alive?: boolean;
  };
  quiesce?: {
    state?: string;
    admissions_open?: boolean;
  };
}

interface RawJobs {
  matched?: number;
  total?: number;
}

interface RawSearchActivity {
  records?: Array<{ started_at?: number }>;
  has_more?: boolean;
}

function authHeaders(): Record<string, string> {
  const capability = readMonitorCapability();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (capability) {
    headers.Authorization = `Bearer ${capability}`;
  }
  return headers;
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

  let indexing24h: number | null = null;
  if (jobsResult.status === "fulfilled") {
    const matched = jobsResult.value.matched;
    if (typeof matched === "number") {
      indexing24h = matched;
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

  return {
    runState,
    serving,
    errorCount,
    indexing24h,
    searches24h,
    searches24hHasMore,
    updatedAt: Date.now(),
  };
}

export function useServiceStatus(pollMs = 10000): ServiceStatusSnapshot {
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
  }, [pollMs]);

  return status;
}
