import type {
  ServiceStatusSnapshot,
  StorageNamespaceSummary,
  StorageSummarySnapshot,
} from "./status";

export interface RepositoryRecord {
  root: string;
  prefix: string;
  enrolled: boolean;
  status: string;
  repository_root: string | null;
  git_common_dir: string | null;
  is_worktree: boolean | null;
  watching: boolean | null;
  resident: { ref_count: number; idle_seconds: number } | null;
  last_indexed: string | null;
  declared_collections: string[];
  files_missing?: boolean | null;
  storage_schema_version?: number | null;
  unsupported_format?: boolean | null;
  format_reason?: string | null;
}

export type RepositoryDataState =
  | "ready"
  | "updating"
  | "not_added"
  | "missing_files"
  | "empty"
  | "unsupported_format";

export type RepositoryWarningKind =
  "missing_files" | "empty" | "unsupported_format";

export interface RepositoryDataWarning {
  kind: RepositoryWarningKind;
  label: string;
  detail: string;
}

export interface RepositoryDataStateInfo {
  primaryState: RepositoryDataState;
  warnings: RepositoryDataWarning[];
  hasWarning: boolean;
  storageBytes: number | null;
  namespace: StorageNamespaceSummary | null;
}

export interface RepositoryGroup {
  id: string;
  name: string;
  repositoryRoot: string;
  primary: RepositoryRecord | null;
  worktrees: RepositoryRecord[];
}

const CAPABILITY_STORAGE_KEY = "vaultspec-monitor-capability";

function storeCapability(token: string): void {
  try {
    window.localStorage.setItem(CAPABILITY_STORAGE_KEY, token);
  } catch {
    // Ignore restricted localStorage.
  }
  try {
    window.sessionStorage.setItem(CAPABILITY_STORAGE_KEY, token);
  } catch {
    // Ignore restricted sessionStorage.
  }
}

function loadStoredCapability(): string | null {
  try {
    const persisted = window.localStorage.getItem(CAPABILITY_STORAGE_KEY);
    if (persisted) return persisted;
  } catch {
    // Ignore restricted localStorage.
  }
  try {
    return window.sessionStorage.getItem(CAPABILITY_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function readMonitorCapability(): string | null {
  if (typeof window === "undefined") return null;

  const hash = window.location.hash;
  if (hash.startsWith("#capability=")) {
    const token = decodeURIComponent(hash.slice("#capability=".length)).trim();
    if (token) {
      storeCapability(token);
      window.history.replaceState(
        null,
        "",
        window.location.pathname + window.location.search,
      );
      return token;
    }
  }

  return loadStoredCapability();
}

export function authHeaders(
  includeJsonContent = false,
): Record<string, string> {
  const capability = readMonitorCapability();
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (includeJsonContent) {
    headers["Content-Type"] = "application/json";
  }
  if (capability) {
    headers.Authorization = `Bearer ${capability}`;
  }
  return headers;
}

async function parseErrorMessage(
  response: Response,
  fallback: string,
): Promise<string> {
  try {
    const body = (await response.json()) as {
      error?: string;
      message?: string;
      detail?: string;
    };
    if (typeof body.message === "string" && body.message) return body.message;
    if (typeof body.detail === "string" && body.detail) return body.detail;
    if (typeof body.error === "string" && body.error) return body.error;
  } catch {
    // Non-JSON error body.
  }
  return fallback;
}

export async function fetchRepositories(
  signal?: AbortSignal,
): Promise<RepositoryRecord[]> {
  const response = await fetch("/api/monitor/repositories?limit=200", {
    headers: authHeaders(),
    signal,
  });

  if (!response.ok) {
    throw new Error(
      await parseErrorMessage(response, `Request failed (${response.status})`),
    );
  }

  const payload = (await response.json()) as {
    repositories?: RepositoryRecord[];
  };
  return Array.isArray(payload.repositories) ? payload.repositories : [];
}

export interface DirectoryEntry {
  name: string;
  path: string;
  has_vault: boolean;
  has_git: boolean;
  is_worktree: boolean;
}

export interface DirectoryBrowseResult {
  current_path: string;
  parent_path: string | null;
  drives: string[];
  shortcuts: string[];
  current_has_vault: boolean;
  current_has_git: boolean;
  current_is_worktree: boolean;
  entries: DirectoryEntry[];
}

export async function browseDirectories(
  path?: string,
  signal?: AbortSignal,
): Promise<DirectoryBrowseResult> {
  const query = path ? `?path=${encodeURIComponent(path)}` : "";
  const response = await fetch(`/api/monitor/filesystem/browse${query}`, {
    headers: authHeaders(),
    signal,
  });
  if (!response.ok) {
    throw new Error(
      await parseErrorMessage(
        response,
        `Could not open folder (${response.status})`,
      ),
    );
  }
  return (await response.json()) as DirectoryBrowseResult;
}

export interface EnrollResult {
  ok: boolean;
  root: string;
  status: string;
  watching: boolean;
  watcher_status: string;
}

export async function enrollRepository(
  root: string,
  watch = true,
): Promise<EnrollResult> {
  const response = await fetch("/api/monitor/repositories/enroll", {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify({ root, watch }),
  });
  if (!response.ok) {
    throw new Error(
      await parseErrorMessage(
        response,
        `Could not add folder (${response.status})`,
      ),
    );
  }
  return (await response.json()) as EnrollResult;
}

export interface ReindexOutcome {
  ok: boolean;
  partial?: boolean;
  status: string;
  message?: string;
}

export async function updateRepository(
  root: string,
  rebuild = false,
): Promise<ReindexOutcome> {
  const response = await fetch("/api/monitor/reindex", {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify({
      project_root: root,
      type: "combined",
      clean: rebuild,
      authority: rebuild ? "rebuild" : "publication",
      initiator: {
        kind: "monitor",
        command: rebuild ? "monitor_rebuild" : "monitor_update",
      },
    }),
  });
  let payload: Record<string, unknown> = {};
  try {
    payload = (await response.json()) as Record<string, unknown>;
  } catch {
    // Non-JSON error body.
  }

  if (!response.ok && payload.partial !== true) {
    const domains =
      typeof payload.domains === "object" && payload.domains !== null
        ? Object.values(
            payload.domains as Record<string, Record<string, unknown>>,
          )
        : [];
    const domainError = domains.find(
      (item) => item && item.ok === false && typeof item.detail === "string",
    );
    const message =
      (typeof payload.message === "string" && payload.message) ||
      (domainError && typeof domainError.detail === "string"
        ? domainError.detail
        : `Update failed (${response.status})`);
    throw new Error(message);
  }

  return {
    ok: payload.ok === true,
    partial: payload.partial === true,
    status: typeof payload.status === "string" ? payload.status : "queued",
    message: typeof payload.message === "string" ? payload.message : undefined,
  };
}

export async function removeRepository(root: string): Promise<void> {
  const response = await fetch("/api/monitor/repositories/remove", {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify({ root }),
  });
  if (!response.ok) {
    throw new Error(
      await parseErrorMessage(
        response,
        `Could not remove folder (${response.status})`,
      ),
    );
  }
}

export async function setRepositoryLiveUpdates(
  root: string,
  enabled: boolean,
): Promise<{ active: boolean; status: string }> {
  const endpoint = enabled
    ? "/api/monitor/watcher/start"
    : "/api/monitor/watcher/stop";
  const response = await fetch(endpoint, {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify(
      enabled
        ? { root }
        : {
            root,
            initiator: {
              kind: "monitor",
              command: "monitor_live_updates_stop",
            },
          },
    ),
  });
  if (!response.ok) {
    throw new Error(
      await parseErrorMessage(
        response,
        `Could not update live updates (${response.status})`,
      ),
    );
  }
  const payload = (await response.json()) as {
    started?: boolean;
    stopped?: boolean;
    status?: string;
  };
  return {
    active: enabled ? payload.started === true : payload.stopped !== true,
    status: typeof payload.status === "string" ? payload.status : "",
  };
}

export function normalizeRootKey(path: string): string {
  return path.replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
}

export function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes)) {
    return "—";
  }
  if (bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const digits = value >= 10 || unitIndex === 0 ? 0 : 1;
  return `${value.toFixed(digits)} ${units[unitIndex]}`;
}

export function formatRelativeTime(iso: string | null | undefined): string {
  if (!iso) return "Never updated";
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return "Never updated";
  const diffSeconds = Math.max(0, Math.floor((Date.now() - parsed) / 1000));
  if (diffSeconds < 60) return "Updated just now";
  const minutes = Math.floor(diffSeconds / 60);
  if (minutes < 60) return `Updated ${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `Updated ${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `Updated ${days}d ago`;
}

export function pathBasename(path: string): string {
  const cleaned = path.replace(/\\/g, "/").replace(/\/+$/, "");
  const index = cleaned.lastIndexOf("/");
  return index >= 0 ? cleaned.slice(index + 1) : cleaned;
}

export function projectDisplayName(projectRoot: string): string {
  const cleaned = projectRoot.replace(/\\/g, "/").replace(/\/+$/, "");
  const base = pathBasename(cleaned);
  if (base === "main" || base === "master") {
    const slashIndex = cleaned.lastIndexOf("/");
    if (slashIndex > 0) {
      const parentBase = pathBasename(cleaned.slice(0, slashIndex));
      if (/-worktrees?$/i.test(parentBase)) {
        return parentBase.replace(/-worktrees?$/i, "");
      }
    }
  }
  return base;
}

export function groupRepositories(
  records: ReadonlyArray<RepositoryRecord>,
): RepositoryGroup[] {
  const byProject = new Map<string, RepositoryGroup>();

  for (const record of records) {
    const projectRoot =
      record.repository_root ?? record.git_common_dir ?? record.root;
    const key = normalizeRootKey(projectRoot);
    let group = byProject.get(key);

    if (!group) {
      group = {
        id: key,
        name: projectDisplayName(projectRoot),
        repositoryRoot: projectRoot,
        primary: null,
        worktrees: [],
      };
      byProject.set(key, group);
    }

    const isWorktree =
      record.is_worktree === true ||
      (record.repository_root !== null &&
        normalizeRootKey(record.root) !==
          normalizeRootKey(record.repository_root));

    if (isWorktree) {
      group.worktrees.push(record);
    } else {
      group.primary = record;
    }
  }

  const groups = Array.from(byProject.values());
  groups.sort((a, b) => a.name.localeCompare(b.name));
  for (const group of groups) {
    group.worktrees.sort((a, b) =>
      pathBasename(a.root).localeCompare(pathBasename(b.root)),
    );
  }
  return groups;
}

export function filterRepositoryGroups(
  groups: ReadonlyArray<RepositoryGroup>,
  rawQuery: string,
  predicate?: (record: RepositoryRecord) => boolean,
): RepositoryGroup[] {
  const needle = rawQuery.trim().toLowerCase();
  if (!needle && !predicate) return [...groups];

  const matchesRecord = (
    record: RepositoryRecord,
    allowAllByGroupName: boolean,
  ): boolean => {
    if (predicate && !predicate(record)) return false;
    if (!needle || allowAllByGroupName) return true;
    return (
      pathBasename(record.root).toLowerCase().includes(needle) ||
      record.root.toLowerCase().includes(needle)
    );
  };

  const matched: RepositoryGroup[] = [];
  for (const group of groups) {
    const projectMatches =
      Boolean(needle) &&
      (group.name.toLowerCase().includes(needle) ||
        group.repositoryRoot.toLowerCase().includes(needle));

    const nextPrimary =
      group.primary && matchesRecord(group.primary, projectMatches)
        ? group.primary
        : null;
    const nextWorktrees = group.worktrees.filter((wt) =>
      matchesRecord(wt, projectMatches),
    );

    if (nextPrimary !== null || nextWorktrees.length > 0) {
      matched.push({
        ...group,
        primary: nextPrimary,
        worktrees: nextWorktrees,
      });
    }
  }

  return matched;
}

export function resolveStorageBytes(
  record: RepositoryRecord,
  storage: StorageSummarySnapshot,
): number | null {
  if (!storage.available) return null;
  if (record.prefix && Object.hasOwn(storage.byPrefix, record.prefix)) {
    return storage.byPrefix[record.prefix];
  }
  const key = normalizeRootKey(record.root);
  if (Object.hasOwn(storage.byRoot, key)) {
    return storage.byRoot[key];
  }
  return 0;
}

export function resolveNamespaceSummary(
  record: RepositoryRecord,
  storage: StorageSummarySnapshot,
): StorageNamespaceSummary | null {
  if (!storage.available) return null;
  if (
    record.prefix &&
    storage.byPrefixDetail &&
    Object.hasOwn(storage.byPrefixDetail, record.prefix)
  ) {
    return storage.byPrefixDetail[record.prefix];
  }
  const key = normalizeRootKey(record.root);
  if (storage.byRootDetail && Object.hasOwn(storage.byRootDetail, key)) {
    return storage.byRootDetail[key];
  }
  return null;
}

function hasCollectionNamed(
  collections: ReadonlyArray<string>,
  suffix: string,
): boolean {
  return collections.some(
    (name) => name.endsWith(suffix) || name.includes(`${suffix}_g`),
  );
}

export function resolveRepositoryDataState(
  record: RepositoryRecord,
  options: {
    storage: StorageSummarySnapshot;
    serviceStatus?: ServiceStatusSnapshot;
    isJobActive?: boolean;
  },
): RepositoryDataStateInfo {
  const { storage, serviceStatus, isJobActive = false } = options;
  const storageBytes = resolveStorageBytes(record, storage);
  const namespace = resolveNamespaceSummary(record, storage);
  const warnings: RepositoryDataWarning[] = [];

  const missingFiles =
    record.status === "orphaned" ||
    record.status === "unverifiable" ||
    record.files_missing === true;

  if (missingFiles) {
    const unreachable = record.status === "unverifiable";
    warnings.push({
      kind: "missing_files",
      label: unreachable ? "Folder unreachable" : "No files on disk",
      detail: unreachable
        ? "Drive or folder cannot be reached right now."
        : "Folder or worktree has no real files on disk.",
    });
  }

  const rootKey = normalizeRootKey(record.root);
  const currentSchema = serviceStatus?.schemaVersion ?? 2;
  const oldSchemaVersion =
    typeof record.storage_schema_version === "number" &&
    record.storage_schema_version !== currentSchema;
  const isNonconforming =
    serviceStatus?.nonconformingRoots?.includes(rootKey) ?? false;
  const isQuarantined =
    Boolean(record.prefix) &&
    (serviceStatus?.quarantinedPrefixes?.includes(record.prefix) ?? false);
  const unstampedData =
    namespace !== null &&
    namespace.collections.length > 0 &&
    Object.keys(namespace.models).length === 0;
  const expectedModel = serviceStatus?.expectedEmbeddingModel;
  const modelMismatch =
    Boolean(expectedModel) &&
    namespace !== null &&
    Object.values(namespace.models).some((model) => model !== expectedModel);

  if (
    record.unsupported_format === true ||
    oldSchemaVersion ||
    isNonconforming ||
    isQuarantined ||
    unstampedData ||
    modelMismatch
  ) {
    warnings.push({
      kind: "unsupported_format",
      label: "Old format",
      detail:
        record.format_reason ||
        "Collection uses an older format that is no longer supported. Rebuild to update.",
    });
  }

  const hasLiveSurvey =
    storage.available &&
    storage.liveAvailable === true &&
    (storage.byPrefixDetail !== undefined ||
      storage.byRootDetail !== undefined);

  if (record.enrolled && !isJobActive && hasLiveSurvey) {
    if (namespace === null || namespace.collections.length === 0) {
      warnings.push({
        kind: "empty",
        label: "Empty collection",
        detail: "No search data is stored yet. Click Update to index.",
      });
    } else if (namespace.pointsVerified) {
      if (namespace.points === 0) {
        warnings.push({
          kind: "empty",
          label: "Empty collection",
          detail:
            "Stored search collections are empty (0 items). Click Update to index.",
        });
      } else {
        const emptyParts: string[] = [];
        if (
          hasCollectionNamed(namespace.collections, "vault_docs") &&
          namespace.vaultPoints === 0
        ) {
          emptyParts.push("vault");
        }
        if (
          hasCollectionNamed(namespace.collections, "codebase_docs") &&
          namespace.codePoints === 0
        ) {
          emptyParts.push("code");
        }
        if (emptyParts.length > 0) {
          const label =
            emptyParts.length === 1
              ? `${emptyParts[0] === "vault" ? "Vault" : "Code"} collection empty`
              : "Empty collections";
          warnings.push({
            kind: "empty",
            label,
            detail: `The ${emptyParts.join(" and ")} search collection has 0 items.`,
          });
        }
      }
    }
  }

  let primaryState: RepositoryDataState;
  if (warnings.some((item) => item.kind === "missing_files")) {
    primaryState = "missing_files";
  } else if (warnings.some((item) => item.kind === "unsupported_format")) {
    primaryState = "unsupported_format";
  } else if (warnings.some((item) => item.kind === "empty")) {
    primaryState = "empty";
  } else if (isJobActive) {
    primaryState = "updating";
  } else if (!record.enrolled) {
    primaryState = "not_added";
  } else {
    primaryState = "ready";
  }

  return {
    primaryState,
    warnings,
    hasWarning: warnings.length > 0,
    storageBytes,
    namespace,
  };
}
