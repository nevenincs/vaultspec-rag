import {
  pathBasename,
  readMonitorCapability,
  type RepositoryRecord,
} from "./repositories";
import type { SearchResultPayload } from "./search-hit.generated";

export type SearchSourceType = "combined" | "code" | "vault" | "document";

const RESULT_SOURCES: Record<SearchResultPayload["source"], true> = {
  vault: true,
  codebase: true,
  document: true,
};

/** A result tagged with the repository root that was searched for it. */
export type SearchHit = SearchResultPayload & { project_root?: string };

/** Accept one wire result, refusing a payload that is not of the served shape. */
export function parseSearchHit(raw: unknown, projectRoot?: string): SearchHit {
  const hit = raw as Partial<SearchResultPayload> | null | undefined;
  if (
    !hit?.source ||
    !Object.hasOwn(RESULT_SOURCES, hit.source) ||
    typeof hit.location?.path !== "string" ||
    typeof hit.text?.indexed_chunk_text !== "string"
  ) {
    throw new Error(
      "The service returned a result in a shape this monitor does not read.",
    );
  }
  return { ...(hit as SearchResultPayload), project_root: projectRoot };
}

export interface SearchExecutionResult {
  results: SearchHit[];
  summary: string;
  durationSeconds: number | null;
  searchedRoots: string[];
  warnings: string[];
}

interface RawSearchResponse {
  ok?: boolean;
  error?: string;
  message?: string;
  results?: unknown[];
  summary?: string;
  timing?: {
    search_seconds?: number;
    worker_service_seconds?: number;
  };
}

async function postSingleRootSearch(params: {
  query: string;
  type: SearchSourceType;
  projectRoot: string;
  topK: number;
  signal?: AbortSignal;
}): Promise<{
  results: SearchHit[];
  summary: string;
  durationSeconds: number | null;
}> {
  const capability = readMonitorCapability();
  const headers: Record<string, string> = {
    Accept: "application/json",
    "Content-Type": "application/json",
  };
  if (capability) {
    headers.Authorization = `Bearer ${capability}`;
  }

  const response = await fetch("/api/monitor/search", {
    method: "POST",
    headers,
    body: JSON.stringify({
      query: params.query,
      type: params.type,
      project_root: params.projectRoot,
      top_k: params.topK,
    }),
    signal: params.signal,
  });

  let payload: RawSearchResponse = {};
  try {
    payload = (await response.json()) as RawSearchResponse;
  } catch {
    // Non-JSON response body.
  }

  if (!response.ok || payload.ok === false) {
    const message =
      (typeof payload.message === "string" && payload.message) ||
      (typeof payload.error === "string" && payload.error) ||
      `Search failed (${response.status})`;
    throw new Error(message);
  }

  const rows = Array.isArray(payload.results)
    ? payload.results.map((item) => parseSearchHit(item, params.projectRoot))
    : [];

  const duration =
    typeof payload.timing?.search_seconds === "number"
      ? payload.timing.search_seconds
      : typeof payload.timing?.worker_service_seconds === "number"
        ? payload.timing.worker_service_seconds
        : null;

  return {
    results: rows,
    summary: typeof payload.summary === "string" ? payload.summary : "",
    durationSeconds: duration,
  };
}

export async function executeSearch(params: {
  query: string;
  type: SearchSourceType;
  selectedRoot: string;
  repositories: ReadonlyArray<RepositoryRecord>;
  topK?: number;
  signal?: AbortSignal;
}): Promise<SearchExecutionResult> {
  const topK = params.topK ?? 10;

  if (params.selectedRoot !== "all") {
    const single = await postSingleRootSearch({
      query: params.query,
      type: params.type,
      projectRoot: params.selectedRoot,
      topK,
      signal: params.signal,
    });
    return {
      results: single.results,
      summary:
        single.summary ||
        `Found ${single.results.length} ${single.results.length === 1 ? "result" : "results"}.`,
      durationSeconds: single.durationSeconds,
      searchedRoots: [params.selectedRoot],
      warnings: [],
    };
  }

  const enrolledActive = params.repositories.filter(
    (row) => row.enrolled && row.status !== "orphaned",
  );
  const candidates =
    enrolledActive.length > 0
      ? enrolledActive
      : params.repositories.filter((row) => row.status !== "orphaned");

  if (candidates.length === 0) {
    throw new Error(
      "No active indexed repositories are available to search. Select a repository or start the local service.",
    );
  }

  const startedAt = performance.now();
  const settled = await Promise.allSettled(
    candidates.map((repo) =>
      postSingleRootSearch({
        query: params.query,
        type: params.type,
        projectRoot: repo.root,
        topK,
        signal: params.signal,
      }),
    ),
  );

  const merged: SearchHit[] = [];
  const searchedRoots: string[] = [];
  const warnings: string[] = [];

  settled.forEach((outcome, index) => {
    const repo = candidates[index];
    if (outcome.status === "fulfilled") {
      searchedRoots.push(repo.root);
      merged.push(...outcome.value.results);
    } else if (!params.signal?.aborted) {
      const reason =
        outcome.reason instanceof Error
          ? outcome.reason.message
          : "Search failed";
      warnings.push(`${pathBasename(repo.root)}: ${reason}`);
    }
  });

  if (searchedRoots.length === 0 && warnings.length > 0) {
    throw new Error(warnings[0]);
  }

  merged.sort((a, b) => b.score - a.score);
  const elapsedSeconds = (performance.now() - startedAt) / 1000;

  return {
    results: merged.slice(0, topK),
    summary: `Found ${merged.length} ${merged.length === 1 ? "result" : "results"} across ${searchedRoots.length} ${searchedRoots.length === 1 ? "root" : "roots"}.`,
    durationSeconds: elapsedSeconds,
    searchedRoots,
    warnings,
  };
}
