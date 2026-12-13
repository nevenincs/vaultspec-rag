import {
  pathBasename,
  readMonitorCapability,
  type RepositoryRecord,
} from "./repositories";

export type SearchSourceType = "combined" | "code" | "vault" | "document";

const RESULT_SOURCES = ["vault", "codebase", "document"] as const;
const FRESHNESS_STATES = ["current", "stale", "unverifiable"] as const;
const LOCATOR_KINDS = [
  "byte",
  "page",
  "sheet",
  "line",
  "char",
  "none",
] as const;

export interface DocumentLocatorItem {
  kind: (typeof LOCATOR_KINDS)[number];
  value: number | string;
  end: number | string | null;
}

/** One search result exactly as the service puts it on the wire. */
export interface SearchResultItem {
  id: string;
  path: string;
  title: string;
  score: number;
  snippet: string;
  content: string;
  source: (typeof RESULT_SOURCES)[number];
  doc_type: string;
  feature: string;
  date: string;
  status: string;
  related: string[];
  language: string;
  line_start: number | null;
  line_end: number | null;
  node_type: string | null;
  function_name: string | null;
  class_name: string | null;
  module_path: string | null;
  signature: string | null;
  part: number | null;
  part_count: number | null;
  previous_part: string | null;
  next_part: string | null;
  source_path: string | null;
  preprocessor_id: string | null;
  anchor: string | null;
  locator: string | DocumentLocatorItem | null;
  section: string | null;
  document_metadata: Record<string, unknown>;
  unit_metadata: Record<string, unknown>;
  extractor_id: string | null;
  extractor_version: string | null;
  freshness: (typeof FRESHNESS_STATES)[number];
  stale_reason: string | null;
}

/** A result tagged with the repository root that was searched for it. */
export interface SearchHit extends SearchResultItem {
  project_root?: string;
}

function asString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function asNullableString(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function asNullableNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function asRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asLocatorValue(value: unknown): number | string | null {
  return typeof value === "string" || typeof value === "number" ? value : null;
}

function asLocator(value: unknown): SearchResultItem["locator"] {
  if (typeof value === "string") return value;
  const record = asRecord(value);
  const kind = LOCATOR_KINDS.find((entry) => entry === record.kind);
  const start = asLocatorValue(record.value);
  if (kind === undefined || start === null) return null;
  return { kind, value: start, end: asLocatorValue(record.end) };
}

export function normalizeSearchResultItem(
  raw: unknown,
  projectRoot?: string,
): SearchHit {
  const item = asRecord(raw);
  const path = asString(item.path);
  const source = RESULT_SOURCES.find((entry) => entry === item.source);
  if (source === undefined) {
    throw new Error("The service returned a result with an unknown source.");
  }
  const related = Array.isArray(item.related)
    ? item.related.filter((entry): entry is string => typeof entry === "string")
    : [];

  return {
    id: asString(item.id, path),
    path,
    title: asString(item.title, path),
    score:
      typeof item.score === "number" && Number.isFinite(item.score)
        ? item.score
        : 0,
    snippet: asString(item.snippet),
    content: asString(item.content),
    source,
    doc_type: asString(item.doc_type),
    feature: asString(item.feature),
    date: asString(item.date),
    status: asString(item.status),
    related,
    language: asString(item.language),
    line_start: asNullableNumber(item.line_start),
    line_end: asNullableNumber(item.line_end),
    node_type: asNullableString(item.node_type),
    function_name: asNullableString(item.function_name),
    class_name: asNullableString(item.class_name),
    module_path: asNullableString(item.module_path),
    signature: asNullableString(item.signature),
    part: asNullableNumber(item.part),
    part_count: asNullableNumber(item.part_count),
    previous_part: asNullableString(item.previous_part),
    next_part: asNullableString(item.next_part),
    source_path: asNullableString(item.source_path),
    preprocessor_id: asNullableString(item.preprocessor_id),
    anchor: asNullableString(item.anchor),
    locator: asLocator(item.locator),
    section: asNullableString(item.section),
    document_metadata: asRecord(item.document_metadata),
    unit_metadata: asRecord(item.unit_metadata),
    extractor_id: asNullableString(item.extractor_id),
    extractor_version: asNullableString(item.extractor_version),
    freshness:
      FRESHNESS_STATES.find((entry) => entry === item.freshness) ??
      "unverifiable",
    stale_reason: asNullableString(item.stale_reason),
    project_root: projectRoot,
  };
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
    ? payload.results.map((item) =>
        normalizeSearchResultItem(item, params.projectRoot),
      )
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
