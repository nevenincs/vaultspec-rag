import { execFile } from "node:child_process";
import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import {
  access,
  open,
  opendir,
  readdir,
  readFile,
  stat,
} from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, parse, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import type { IncomingMessage, ServerResponse } from "node:http";
import type { Duplex } from "node:stream";
import {
  defaultReadinessWindowSeconds,
  lifecycleBudgetMilliseconds,
} from "../lifecycle-budget.ts";

const prefix = "/api/monitor";
const maxResponseBytes = 32 * 1024 * 1024;
const maxRequestBytes = 8192;
// How long a refusal waits for the body of the request it refuses.
const refusalDrainMilliseconds = 3000;
declare const MONITOR_COMPILED: boolean;
const checkout =
  typeof MONITOR_COMPILED !== "undefined" && MONITOR_COMPILED
    ? undefined
    : fileURLToPath(new URL("../../../", import.meta.url));
type LifecycleVerb = "status" | "start" | "stop" | "restart";
let lifecyclePython: string | undefined;
class InvalidRequestError extends Error {}
// Peg the per-process secret to globalThis so Vite config reloads in the same
// server process do not rotate the token and invalidate active sessions.
const capabilitySymbol = Symbol.for("vaultspec.monitor.capability");
const capabilityStore = globalThis as Record<symbol, string | undefined>;
const capability =
  capabilityStore[capabilitySymbol] ??
  (capabilityStore[capabilitySymbol] = randomBytes(32).toString("base64url"));

type Connection = { port: number; token: string };

function object(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function sameOriginRequest(request: IncomingMessage): boolean {
  const host = request.headers.host;
  if (!host) return false;
  try {
    const target = new URL(`http://${host}`);
    const origin = request.headers.origin;
    return !origin || new URL(origin).host === target.host;
  } catch {
    return false;
  }
}

function digest(value: string): Buffer {
  return createHash("sha256").update(value).digest();
}

function authorized(request: IncomingMessage): boolean {
  const header = request.headers.authorization;
  return (
    typeof header === "string" &&
    header.startsWith("Bearer ") &&
    timingSafeEqual(digest(header.slice(7)), digest(capability))
  );
}

/** A fragment never reaches a server, a referrer or another loopback port. */
export function monitorAccess(port: number): string {
  return `http://127.0.0.1:${port}/#capability=${capability}`;
}

async function connection(): Promise<Connection> {
  const directory =
    process.env.VAULTSPEC_RAG_STATUS_DIR || join(homedir(), ".vaultspec-rag");
  let status: Record<string, unknown> = {};
  try {
    const file = await open(join(directory, "service.json"), "r");
    try {
      const buffer = Buffer.alloc(65537);
      const { bytesRead } = await file.read(buffer, 0, buffer.length, 0);
      if (bytesRead <= 65536)
        status = object(
          JSON.parse(buffer.subarray(0, bytesRead).toString("utf8")),
        );
    } finally {
      await file.close();
    }
  } catch {
    // A missing discovery file is normal while the local service is stopped.
  }
  const override = process.env.VAULTSPEC_RAG_PORT;
  const port = override ? Number(override) : status.port;
  if (
    typeof port !== "number" ||
    !Number.isInteger(port) ||
    port < 1 ||
    port > 65535
  ) {
    throw new Error(
      "No local service is recorded. Start vaultspec-rag to see live work.",
    );
  }
  const token = status.service_token ?? status.token;
  return {
    port,
    token:
      typeof token === "string" && (!override || port === status.port)
        ? token
        : "",
  };
}

async function responseJSON(
  response: Response,
): Promise<Record<string, unknown>> {
  if (!response.body)
    throw new Error("The local service returned no response.");
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maxResponseBytes) {
        await reader.cancel();
        throw new Error(
          "The local service response exceeded the monitor window.",
        );
      }
      chunks.push(value);
    }
    const value: unknown = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      throw new Error("The local service returned an invalid response.");
    }
    return object(value);
  } finally {
    reader.releaseLock();
  }
}

async function requestBody(
  request: IncomingMessage,
  signal: AbortSignal,
): Promise<string> {
  const chunks: Buffer[] = [];
  let size = 0;
  const abort = () => request.destroy(new Error("The job action timed out."));
  signal.addEventListener("abort", abort, { once: true });
  try {
    signal.throwIfAborted();
    for await (const chunk of request) {
      const buffer = Buffer.isBuffer(chunk)
        ? chunk
        : Buffer.from(chunk as Uint8Array);
      size += buffer.byteLength;
      if (size > maxRequestBytes)
        throw new Error("The job action is too large.");
      chunks.push(buffer);
    }
  } finally {
    signal.removeEventListener("abort", abort);
  }
  const body = Buffer.concat(chunks).toString("utf8");
  try {
    JSON.parse(body);
  } catch {
    throw new InvalidRequestError("The monitor operation requires valid JSON.");
  }
  return body;
}

function allowedRoute(path: string, method: string): boolean {
  if (method === "GET") {
    return [
      "/health",
      "/jobs",
      "/search-activity",
      "/logs/json",
      "/lifecycle",
      "/service-state",
      "/runtime-observations",
      "/repositories",
      "/storage/survey",
      "/projects",
      "/watcher",
      "/filesystem/browse",
    ].includes(path);
  }
  const job = "/jobs/[a-zA-Z0-9_-]{1,128}";
  return (
    (method === "PUT" && new RegExp(`^${job}/desired-state$`).test(path)) ||
    (method === "POST" && new RegExp(`^${job}/retry$`).test(path)) ||
    (method === "POST" &&
      [
        "/lifecycle/start",
        "/lifecycle/stop",
        "/lifecycle/restart",
        "/pause",
        "/resume",
        "/repositories/enroll",
        "/repositories/remove",
        "/projects/evict",
        "/watcher/start",
        "/watcher/stop",
        "/reindex",
        "/clean",
        "/search",
      ].includes(path)) ||
    (method === "DELETE" && new RegExp(`^${job}$`).test(path))
  );
}

function redact(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(redact);
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value)
      .filter(
        ([key]) =>
          ![
            "service_token",
            "token",
            "borrower_capability",
            "monitor_url",
          ].includes(key),
      )
      .map(([key, entry]) => [key, redact(entry)]),
  );
}

// The owner reads its store readiness window from this environment, so the
// wait on the owner follows the window the operator set rather than the
// default a page has to assume.
function readinessWindowSeconds(): number {
  const configured = Number(process.env.VAULTSPEC_RAG_QDRANT_READY_TIMEOUT);
  return Number.isFinite(configured) && configured > 0
    ? configured
    : defaultReadinessWindowSeconds;
}

function timeout(path: string): number {
  const budget = lifecycleBudgetMilliseconds(readinessWindowSeconds());
  if (path === "/lifecycle/start") return budget.start;
  if (path === "/lifecycle/restart") return budget.restart;
  if (path === "/lifecycle/stop") return budget.stop;
  if (path === "/search") return 60000;
  if (path === "/filesystem/browse") return 10000;
  if (
    [
      "/lifecycle",
      "/repositories",
      "/storage/survey",
      "/watcher",
      "/watcher/start",
      "/watcher/stop",
      "/reindex",
    ].includes(path)
  )
    return 30000;
  if (
    [
      "/pause",
      "/resume",
      "/repositories/enroll",
      "/repositories/remove",
      "/projects/evict",
      "/clean",
    ].includes(path)
  )
    return 120000;
  return 5000;
}

async function pythonRuntime(signal: AbortSignal): Promise<string> {
  const managed = process.env.VAULTSPEC_RAG_MONITOR_PYTHON;
  if (managed) {
    if (!isAbsolute(managed))
      throw new Error("The managed monitor Python path must be absolute.");
    await access(managed);
    return managed;
  }
  if (!checkout) throw new Error("No source Python runtime is available.");
  if (lifecyclePython) return lifecyclePython;
  const interpreter =
    process.platform === "win32" ? "Scripts/python.exe" : "bin/python";
  const toolsDirectory = await new Promise<string>((resolve) => {
    execFile(
      "uv",
      ["tool", "dir"],
      {
        cwd: checkout,
        encoding: "utf8",
        shell: false,
        windowsHide: true,
        timeout: 5000,
        maxBuffer: 8192,
        signal,
      },
      (error, stdout) => resolve(error ? "" : stdout.trim()),
    );
  });
  const candidates = [join(checkout, ".venv", interpreter)];
  if (isAbsolute(toolsDirectory) && !/[\r\n]/.test(toolsDirectory))
    candidates.unshift(join(toolsDirectory, "vaultspec-rag", interpreter));
  for (const candidate of candidates) {
    try {
      await access(candidate);
      lifecyclePython = candidate;
      return candidate;
    } catch {
      // An unenrolled tool can still use the checkout's Python environment.
    }
  }
  throw new Error("No local Python runtime is available for service controls.");
}

async function runOwner(
  args: string[],
  path: string,
  maxBuffer: number,
  signal: AbortSignal,
): Promise<{
  error: (Error & { code?: string | number; killed?: boolean }) | null;
  payload: Record<string, unknown>;
}> {
  const override = process.env.VAULTSPEC_RAG_MONITOR_OWNER;
  if (override && !isAbsolute(override))
    throw new Error("The monitor owner override must be an absolute path.");
  const packaged =
    (!checkout || !!override) && !process.env.VAULTSPEC_RAG_MONITOR_PYTHON;
  const executable = packaged
    ? (override ??
      join(
        dirname(process.execPath),
        process.platform === "win32" ? "vaultspec-rag.exe" : "vaultspec-rag",
      ))
    : await pythonRuntime(signal);
  await access(executable);
  const { error, stdout } = await new Promise<{
    error: (Error & { code?: string | number; killed?: boolean }) | null;
    stdout: string;
  }>((resolve) => {
    execFile(
      executable,
      packaged ? args : ["-P", "-m", "vaultspec_rag", ...args],
      {
        cwd: packaged ? dirname(executable) : checkout,
        env: {
          ...process.env,
          ...(checkout && !packaged
            ? { PYTHONPATH: join(checkout, "src") }
            : {}),
          PYTHONUTF8: "1",
        },
        encoding: "utf8",
        shell: false,
        windowsHide: true,
        timeout: timeout(path),
        maxBuffer,
        signal,
      },
      (error, stdout) => resolve({ error, stdout }),
    );
  });
  if (error && (error.killed || typeof error.code !== "number")) throw error;
  const payload = object(JSON.parse(stdout));
  return { error, payload };
}

async function lifecycle(
  verb: LifecycleVerb,
  signal: AbortSignal,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  const { error, payload } = await runOwner(
    ["server", verb, "--json"],
    verb === "status" ? "/lifecycle" : `/lifecycle/${verb}`,
    1024 * 1024,
    signal,
  );
  if (typeof payload.ok !== "boolean" || payload.command !== `service.${verb}`)
    throw new Error("The lifecycle owner returned an invalid response.");
  if (verb === "status") {
    if (error && ![3, 4, 5].includes(Number(error.code))) throw error;
    const state = object(payload.data).state;
    if (typeof state !== "string" || !state)
      throw new Error("The lifecycle owner returned no service state.");
    payload.state = state;
    // The page cannot read the operator's readiness window, so it is given
    // the waits this server applies and outlasts them.
    payload.budget = lifecycleBudgetMilliseconds(readinessWindowSeconds());
    return { status: 200, payload };
  }
  return { status: error || !payload.ok ? 503 : 200, payload };
}

async function persistedInventory(
  route: URL,
  signal: AbortSignal,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  const { error, payload } = await runOwner(
    [
      "server",
      "inventory",
      route.pathname.slice(1),
      JSON.stringify(Object.fromEntries(route.searchParams)),
    ],
    route.pathname,
    maxResponseBytes,
    signal,
  );
  if (error && ![2, 3].includes(Number(error.code))) throw error;
  if (payload.command !== "server.inventory" || typeof payload.ok !== "boolean")
    throw new Error("The inventory owner returned an invalid response.");
  return {
    status: error ? (Number(error.code) === 2 ? 400 : 503) : 200,
    payload: error ? payload : object(payload.data),
  };
}

async function isDirectory(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isDirectory();
  } catch {
    return false;
  }
}

async function inspectDirectoryKind(dirPath: string): Promise<{
  has_vault: boolean;
  has_git: boolean;
  is_worktree: boolean;
}> {
  const [hasVault, gitStat] = await Promise.all([
    isDirectory(join(dirPath, ".vault")),
    stat(join(dirPath, ".git")).catch(() => null),
  ]);
  if (!gitStat) {
    return { has_vault: hasVault, has_git: false, is_worktree: false };
  }
  return {
    has_vault: hasVault,
    has_git: true,
    is_worktree: gitStat.isFile(),
  };
}

const SKIPPED_BROWSE_DIRS = new Set([
  ".git",
  ".venv",
  "__pycache__",
  "node_modules",
  "$recycle.bin",
  "system volume information",
]);

async function listAvailableDrives(): Promise<string[]> {
  if (process.platform !== "win32") return ["/"];
  const letters = "CDEFGHIJKLMNOPQRSTUVWXYZ".split("");
  const checks = await Promise.all(
    letters.map(async (letter) => {
      const root = `${letter}:\\`;
      try {
        await access(root);
        return root;
      } catch {
        return null;
      }
    }),
  );
  return checks.filter((item): item is string => item !== null);
}

async function browseFilesystem(
  rawPath: string | null,
  signal: AbortSignal,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  signal.throwIfAborted();
  const [drives, defaultDir] = await Promise.all([
    listAvailableDrives(),
    (async () => {
      const candidate = checkout ? dirname(checkout) : homedir();
      return (await isDirectory(candidate)) ? candidate : homedir();
    })(),
  ]);

  const shortcuts: string[] = [];
  for (const candidate of [
    checkout ? dirname(checkout) : undefined,
    checkout,
    homedir(),
  ]) {
    if (
      candidate &&
      !shortcuts.some(
        (item) => item.toLowerCase() === candidate.toLowerCase(),
      ) &&
      (await isDirectory(candidate))
    ) {
      shortcuts.push(candidate);
    }
  }

  const cleanedRaw = rawPath
    ? rawPath.trim().replace(/^["']+|["']+$/g, "")
    : "";
  const expandedRaw =
    cleanedRaw === "~"
      ? homedir()
      : cleanedRaw.startsWith("~/") || cleanedRaw.startsWith("~\\")
        ? join(homedir(), cleanedRaw.slice(2))
        : cleanedRaw;
  const target = expandedRaw ? resolve(expandedRaw) : defaultDir;
  if (!(await isDirectory(target))) {
    return {
      status: 400,
      payload: {
        ok: false,
        error: "directory_not_found",
        message: `Folder does not exist: ${target}`,
      },
    };
  }

  let dirEntries;
  try {
    dirEntries = await readdir(target, { withFileTypes: true });
  } catch {
    return {
      status: 400,
      payload: {
        ok: false,
        error: "directory_unreadable",
        message: `Cannot open folder: ${target}`,
      },
    };
  }

  const folders = dirEntries
    .filter(
      (entry) =>
        entry.isDirectory() &&
        !SKIPPED_BROWSE_DIRS.has(entry.name.toLowerCase()) &&
        !entry.name.startsWith("."),
    )
    .sort((a, b) => a.name.localeCompare(b.name))
    .slice(0, 200);

  const [currentKind, inspectedEntries] = await Promise.all([
    inspectDirectoryKind(target),
    Promise.all(
      folders.map(async (entry) => {
        const entryPath = join(target, entry.name);
        const kind = await inspectDirectoryKind(entryPath);
        return {
          name: entry.name,
          path: entryPath,
          ...kind,
        };
      }),
    ),
  ]);

  const parsed = parse(target);
  const parentPath =
    parsed.root.toLowerCase() === target.toLowerCase() ? null : dirname(target);

  return {
    status: 200,
    payload: {
      ok: true,
      current_path: target,
      parent_path: parentPath,
      drives,
      shortcuts,
      current_has_vault: currentKind.has_vault,
      current_has_git: currentKind.has_git,
      current_is_worktree: currentKind.is_worktree,
      entries: inspectedEntries,
    },
  };
}

async function hasRealFiles(root: string): Promise<boolean> {
  try {
    const dir = await opendir(root);
    try {
      for (;;) {
        const entry = await dir.read();
        if (!entry) return false;
        if (entry.name !== ".git") return true;
      }
    } finally {
      await dir.close();
    }
  } catch {
    return false;
  }
}

async function readManifestRoots(): Promise<
  Record<string, Record<string, unknown>>
> {
  const directory =
    process.env.VAULTSPEC_RAG_STATUS_DIR || join(homedir(), ".vaultspec-rag");
  try {
    const raw = await readFile(
      join(directory, "storage-manifest.json"),
      "utf8",
    );
    const parsed = object(JSON.parse(raw));
    return object(parsed.roots) as Record<string, Record<string, unknown>>;
  } catch {
    return {};
  }
}

async function enrichRepositoriesPayload(
  payload: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const rawRepos = payload.repositories;
  if (!Array.isArray(rawRepos)) return payload;

  const manifestRoots = await readManifestRoots();
  const enriched = await Promise.all(
    rawRepos.map(async (item) => {
      const repo = object(item);
      const root = typeof repo.root === "string" ? repo.root : "";
      const prefixKey = typeof repo.prefix === "string" ? repo.prefix : "";
      const status = typeof repo.status === "string" ? repo.status : "";
      const manifestEntry = prefixKey ? object(manifestRoots[prefixKey]) : {};

      let schemaVersion: number | null =
        typeof manifestEntry.storage_schema_version === "number"
          ? manifestEntry.storage_schema_version
          : null;

      const identities = object(manifestEntry.collection_identity);
      for (const identityValue of Object.values(identities)) {
        const colVer = object(identityValue).storage_schema_version;
        if (typeof colVer === "number") {
          schemaVersion =
            schemaVersion === null ? colVer : Math.min(schemaVersion, colVer);
        }
      }

      const filesMissing =
        status === "orphaned" ||
        status === "unverifiable" ||
        (root ? !(await hasRealFiles(root)) : true);

      return {
        ...repo,
        files_missing: filesMissing,
        ...(schemaVersion !== null
          ? { storage_schema_version: schemaVersion }
          : {}),
      };
    }),
  );

  return {
    ...payload,
    repositories: enriched,
  };
}

async function sendUpstream(
  method: string,
  pathAndSearch: string,
  body: string | undefined,
  signal: AbortSignal,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  const local = await connection();
  const base = `http://127.0.0.1:${local.port}`;
  const send = (token: string) =>
    fetch(`${base}${pathAndSearch}`, {
      method,
      body,
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
      },
      redirect: "error",
      signal,
    });
  let result = await send(local.token);
  let payload = await responseJSON(result);
  if (result.status === 401) {
    const refreshed = await connection();
    if (refreshed.port === local.port && refreshed.token) {
      result = await send(refreshed.token);
      payload = await responseJSON(result);
    }
  }
  return { status: result.status, payload };
}

async function removeRepository(
  body: string,
  signal: AbortSignal,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  const parsed = object(JSON.parse(body));
  const rawRoot = parsed.root;
  if (typeof rawRoot !== "string" || !rawRoot.trim()) {
    throw new InvalidRequestError("A folder path is required.");
  }
  const target = resolve(rawRoot.trim());

  // Best-effort stop live updates and unload in-memory slot before deleting storage.
  try {
    await sendUpstream(
      "POST",
      "/watcher/stop",
      JSON.stringify({ root: target }),
      signal,
    );
  } catch {
    // Service may be offline or watcher already stopped.
  }
  try {
    await sendUpstream(
      "POST",
      "/projects/evict",
      JSON.stringify({ root: target }),
      signal,
    );
  } catch {
    // Service may be offline or project not loaded.
  }

  const { error, payload } = await runOwner(
    ["server", "storage", "delete", "--root", target, "--yes", "--json"],
    "/repositories/remove",
    1024 * 1024,
    signal,
  );
  if (
    error &&
    Number(error.code) === 2 &&
    payload.error === "server_mode_required"
  ) {
    return sendUpstream(
      "POST",
      "/clean",
      JSON.stringify({ project_root: target, type: "combined" }),
      signal,
    );
  }
  if (error && payload.ok !== true) {
    return { status: 503, payload };
  }
  return { status: 200, payload };
}

function reply(
  response: ServerResponse,
  status: number,
  body: Record<string, unknown>,
): void {
  if (response.destroyed) return;
  response.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
  });
  response.end(JSON.stringify(redact(body)));
}

async function forward(
  request: IncomingMessage,
  response: ServerResponse,
): Promise<void> {
  const route = new URL(request.url ?? "/", "http://127.0.0.1");
  route.pathname = route.pathname.slice(prefix.length);
  const method = request.method ?? "GET";
  if (!allowedRoute(route.pathname, method)) {
    reply(response, 404, { ok: false, message: "Unknown monitor operation." });
    return;
  }
  const controller = new AbortController();
  response.once("close", () => controller.abort());
  const signal = AbortSignal.any([
    controller.signal,
    AbortSignal.timeout(timeout(route.pathname)),
  ]);
  const inventory =
    method === "GET" &&
    ["/repositories", "/storage/survey"].includes(route.pathname);
  const upstreamSignal = inventory
    ? AbortSignal.any([signal, AbortSignal.timeout(5000)])
    : signal;
  try {
    const body =
      method === "PUT" || method === "POST"
        ? await requestBody(request, signal)
        : undefined;
    if (route.pathname === "/filesystem/browse") {
      const result = await browseFilesystem(
        route.searchParams.get("path"),
        signal,
      );
      reply(response, result.status, result.payload);
      return;
    }
    if (route.pathname === "/repositories/remove") {
      const result = await removeRepository(body ?? "{}", signal);
      reply(response, result.status, result.payload);
      return;
    }
    if (route.pathname === "/repositories/enroll") {
      const parsed = object(JSON.parse(body ?? "{}"));
      const rawRoot = parsed.root;
      if (typeof rawRoot !== "string" || !rawRoot.trim()) {
        reply(response, 400, {
          ok: false,
          error: "bad_request",
          message: "Choose a folder path to add.",
        });
        return;
      }
      const resolvedRoot = resolve(rawRoot.trim());
      if (!(await isDirectory(resolvedRoot))) {
        reply(response, 400, {
          ok: false,
          error: "directory_not_found",
          message: "This folder does not exist on disk.",
        });
        return;
      }
      if (!(await isDirectory(join(resolvedRoot, ".vault")))) {
        reply(response, 400, {
          ok: false,
          error: "vault_required",
          message:
            "This folder is not set up for Vaultspec (no .vault folder found). Choose a Vaultspec project or worktree.",
        });
        return;
      }
    }
    if (
      route.pathname === "/lifecycle" ||
      route.pathname.startsWith("/lifecycle/")
    ) {
      const parameters: unknown = body === undefined ? {} : JSON.parse(body);
      if (
        route.search ||
        parameters === null ||
        typeof parameters !== "object" ||
        Array.isArray(parameters) ||
        Object.keys(parameters).length !== 0
      ) {
        reply(response, 400, {
          ok: false,
          message:
            "Lifecycle controls accept an empty object and no parameters.",
        });
        return;
      }
      const verb: LifecycleVerb =
        route.pathname === "/lifecycle"
          ? "status"
          : route.pathname === "/lifecycle/start"
            ? "start"
            : route.pathname === "/lifecycle/restart"
              ? "restart"
              : "stop";
      const result = await lifecycle(verb, signal);
      reply(response, result.status, result.payload);
      return;
    }
    const upstream = await sendUpstream(
      method,
      `${route.pathname}${route.search}`,
      body,
      upstreamSignal,
    );
    const payload =
      method === "GET" &&
      route.pathname === "/repositories" &&
      upstream.status === 200
        ? await enrichRepositoriesPayload(upstream.payload)
        : upstream.payload;
    reply(response, upstream.status, payload);
  } catch (error) {
    if (error instanceof InvalidRequestError) {
      reply(response, 400, {
        ok: false,
        message: error.message,
      });
      return;
    }
    if (inventory && !signal.aborted) {
      try {
        const result = await persistedInventory(route, signal);
        const payload =
          route.pathname === "/repositories" && result.status === 200
            ? await enrichRepositoriesPayload(result.payload)
            : result.payload;
        reply(response, result.status, payload);
        return;
      } catch {
        // An unavailable disk reader must not turn missing inventory into zero.
      }
    }
    const message =
      error instanceof Error && error.message.startsWith("No local service")
        ? error.message
        : "The service is not responding. Check that it is running and try again.";
    reply(response, 503, { ok: false, message });
  }
}

/**
 * Answer a request this bridge will not serve, once its body is off the wire.
 *
 * Answering and closing while the caller is still sending resets the
 * connection, and on Windows a reset discards the answer the caller has not
 * read yet: it sees an aborted connection where the refusal should be. A
 * standard client writes headers and body separately, so a body that was
 * declared is discarded unread first and the refusal follows it. A request
 * that declares none is refused at once.
 *
 * The caller is one this bridge has not admitted, so the courtesy is bounded
 * by the same size an admitted request may have and by a short wait. A body
 * declared larger than that is not waited for at all; one that runs past the
 * size, or has not ended in time, is answered there and the connection closed.
 */
function refuse(
  request: IncomingMessage,
  response: ServerResponse,
  status: number,
  body: Record<string, unknown>,
): void {
  const declared = Number(request.headers["content-length"] ?? 0);
  const chunked = request.headers["transfer-encoding"] !== undefined;
  if (request.complete || (!chunked && !(declared > 0))) {
    reply(response, status, body);
    return;
  }
  if (declared > maxRequestBytes) {
    response.setHeader("Connection", "close");
    reply(response, status, body);
    return;
  }
  let discarded = 0;
  let answered = false;
  const answer = (close: boolean) => {
    if (answered) return;
    answered = true;
    clearTimeout(deadline);
    request.off("data", discard);
    if (close) response.setHeader("Connection", "close");
    reply(response, status, body);
  };
  const discard = (chunk: Buffer | string) => {
    discarded += Buffer.byteLength(chunk);
    if (discarded > maxRequestBytes) answer(true);
  };
  const deadline = setTimeout(() => answer(true), refusalDrainMilliseconds);
  request.once("end", () => answer(false));
  request.once("close", () => clearTimeout(deadline));
  request.on("data", discard);
}

/**
 * The listener accepts any network peer, so an upgrade must carry the access
 * capability as well as a matching origin: a browser page cannot attach it,
 * which leaves the development server's live reload to callers that hold it.
 */
export function monitorUpgrade(request: IncomingMessage, socket: Duplex): void {
  if (!sameOriginRequest(request) || !authorized(request)) socket.destroy();
}

export function monitorMiddleware(
  request: IncomingMessage,
  response: ServerResponse,
  next: () => void,
): void {
  if (!sameOriginRequest(request)) {
    refuse(request, response, 403, {
      ok: false,
      message: "Cross-origin requests to the monitor are not allowed.",
    });
    return;
  }
  if (!request.url?.startsWith(`${prefix}/`)) {
    next();
    return;
  }
  if (!authorized(request)) {
    response.setHeader("WWW-Authenticate", "Bearer");
    refuse(request, response, 401, {
      ok: false,
      message:
        "The monitor requires its access link. Open the address reported by `vaultspec-rag server start`, or printed by a monitor you launched directly.",
    });
    return;
  }
  void forward(request, response);
}
