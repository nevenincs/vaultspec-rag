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
}

export interface RepositoryGroup {
  id: string;
  name: string;
  repositoryRoot: string;
  primary: RepositoryRecord | null;
  worktrees: RepositoryRecord[];
}

const CAPABILITY_STORAGE_KEY = "vaultspec-monitor-capability";

export function readMonitorCapability(): string | null {
  if (typeof window === "undefined") return null;

  const hash = window.location.hash;
  if (hash.startsWith("#capability=")) {
    const token = decodeURIComponent(hash.slice("#capability=".length)).trim();
    if (token) {
      try {
        window.sessionStorage.setItem(CAPABILITY_STORAGE_KEY, token);
      } catch {
        // Ignore restricted sessionStorage.
      }
      window.history.replaceState(
        null,
        "",
        window.location.pathname + window.location.search,
      );
      return token;
    }
  }

  try {
    return window.sessionStorage.getItem(CAPABILITY_STORAGE_KEY);
  } catch {
    return null;
  }
}

export async function fetchRepositories(
  signal?: AbortSignal,
): Promise<RepositoryRecord[]> {
  const capability = readMonitorCapability();
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (capability) {
    headers.Authorization = `Bearer ${capability}`;
  }

  const response = await fetch("/api/monitor/repositories?limit=200", {
    headers,
    signal,
  });

  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const body = (await response.json()) as {
        error?: string;
        message?: string;
      };
      if (typeof body.error === "string" && body.error) message = body.error;
      else if (typeof body.message === "string" && body.message)
        message = body.message;
    } catch {
      // Non-JSON error body.
    }
    throw new Error(message);
  }

  const payload = (await response.json()) as {
    repositories?: RepositoryRecord[];
  };
  return Array.isArray(payload.repositories) ? payload.repositories : [];
}

function normalizeKey(path: string): string {
  return path.replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
}

export function pathBasename(path: string): string {
  const cleaned = path.replace(/\\/g, "/").replace(/\/+$/, "");
  const index = cleaned.lastIndexOf("/");
  return index >= 0 ? cleaned.slice(index + 1) : cleaned;
}

export function groupRepositories(
  records: ReadonlyArray<RepositoryRecord>,
): RepositoryGroup[] {
  const byProject = new Map<string, RepositoryGroup>();

  for (const record of records) {
    const projectRoot = record.repository_root ?? record.root;
    const key = normalizeKey(projectRoot);
    let group = byProject.get(key);

    if (!group) {
      group = {
        id: key,
        name: pathBasename(projectRoot),
        repositoryRoot: projectRoot,
        primary: null,
        worktrees: [],
      };
      byProject.set(key, group);
    }

    const isWorktree =
      record.is_worktree === true ||
      (record.repository_root !== null &&
        normalizeKey(record.root) !== normalizeKey(record.repository_root));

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
): RepositoryGroup[] {
  const needle = rawQuery.trim().toLowerCase();
  if (!needle) return [...groups];

  const matched: RepositoryGroup[] = [];
  for (const group of groups) {
    const projectMatches =
      group.name.toLowerCase().includes(needle) ||
      group.repositoryRoot.toLowerCase().includes(needle);

    if (projectMatches) {
      matched.push(group);
      continue;
    }

    const matchingWorktrees = group.worktrees.filter(
      (wt) =>
        pathBasename(wt.root).toLowerCase().includes(needle) ||
        wt.root.toLowerCase().includes(needle),
    );
    const primaryMatches =
      group.primary !== null &&
      (pathBasename(group.primary.root).toLowerCase().includes(needle) ||
        group.primary.root.toLowerCase().includes(needle));

    if (primaryMatches || matchingWorktrees.length > 0) {
      matched.push({
        ...group,
        primary: primaryMatches ? group.primary : null,
        worktrees: matchingWorktrees,
      });
    }
  }

  return matched;
}
