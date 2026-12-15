// Render the monitor in an installed browser against real local routes.
import { spawn } from "node:child_process";
import { readFile, mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { setTimeout as delay } from "node:timers/promises";

const [executable, directory, deliveredURL] = process.argv.slice(2);
if (!executable || !directory)
  throw new Error(
    "Pass the installed browser and an isolated profile directory.",
  );
await mkdir(directory, { recursive: true });
let server;
let monitorAccess;
if (!deliveredURL) {
  const { createServer } = await import("vite");
  const { default: config } = await import("../vite.config.ts");
  // The natively imported config shares this module instance, and with it
  // the capability the middleware enforces.
  ({ monitorAccess } = await import("../src/monitor/server/local-service.ts"));
  server = await createServer({
    ...config,
    configFile: false,
    cacheDir: join(directory, "vite-cache"),
    logLevel: "error",
    server: { ...config.server, port: 0, strictPort: true, host: "127.0.0.1" },
  });
}
let browser;
let socket;
const pending = new Map();
const errors = [];
const network = [];
const requested = new Map();
let backgroundTarget;
let sequence = 0;
let closing = false;
// A host in a high-contrast mode (a Windows CI session can be) reports
// forced colors, and the browser then paints every element's background in the
// system canvas colour whatever the theme styles say. A check of the colours
// the page paints needs the page's own colours, so each page is rendered with
// forced colors off.
const pinAuthorColors = () =>
  send("Emulation.setEmulatedMedia", {
    features: [{ name: "forced-colors", value: "none" }],
  });
const send = (method, params = {}, timeout = 10000) =>
  new Promise((resolve, reject) => {
    const id = ++sequence;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`Browser command timed out: ${method}`));
    }, timeout);
    pending.set(id, { resolve, reject, timer });
    socket.send(JSON.stringify({ id, method, params }));
  });
const evaluate = async (expression, timeout) => {
  const result = await send(
    "Runtime.evaluate",
    { expression, returnByValue: true, awaitPromise: true },
    timeout,
  );
  if (result.exceptionDetails)
    throw new Error(
      result.exceptionDetails.exception?.description ??
        result.exceptionDetails.text,
    );
  return result.result.value;
};
try {
  await server?.listen();
  const address = server?.httpServer.address();
  const url = deliveredURL ?? monitorAccess(address.port);
  browser = spawn(
    executable,
    [
      "--headless=new",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      "--remote-debugging-port=0",
      `--user-data-dir=${directory}`,
      // Kept with failed-test artifacts so a loopback connection failure
      // includes the socket error, not just the browser's generic verdict.
      `--log-net-log=${join(directory, "network-log.json")}`,
      "about:blank",
    ],
    { windowsHide: true, stdio: ["ignore", "ignore", "inherit"] },
  );
  let debuggerPort;
  const deadline = Date.now() + 45000;
  while (!debuggerPort && Date.now() < deadline) {
    try {
      debuggerPort = Number(
        (await readFile(join(directory, "DevToolsActivePort"), "utf8")).split(
          "\n",
        )[0],
      );
    } catch {
      await delay(50);
    }
  }
  if (!debuggerPort)
    throw new Error("The installed browser did not open its debugger.");
  // The debugger port opens before the browser has created its page target.
  let page;
  while (!page && Date.now() < deadline) {
    try {
      const targets = await (
        await fetch(`http://127.0.0.1:${debuggerPort}/json/list`)
      ).json();
      page = targets.find((target) => target.type === "page");
    } catch {
      // The debugger can refuse a request while the browser is still starting.
    }
    if (!page) await delay(50);
  }
  if (!page) throw new Error("The installed browser did not open a page.");
  socket = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  socket.addEventListener("message", (event) => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const reply = pending.get(message.id);
      if (!reply) return;
      pending.delete(message.id);
      clearTimeout(reply.timer);
      if (message.error) reply.reject(new Error(message.error.message));
      else reply.resolve(message.result);
    } else if (message.method === "Runtime.exceptionThrown")
      errors.push(message.params.exceptionDetails);
    else if (message.method === "Fetch.requestPaused") {
      const target = new URL(message.params.request.url);
      const permitted =
        ["data:", "blob:"].includes(target.protocol) ||
        target.origin === new URL(url).origin;
      if (!permitted)
        errors.push(`Outbound browser request blocked: ${target.href}`);
      void send(permitted ? "Fetch.continueRequest" : "Fetch.failRequest", {
        requestId: message.params.requestId,
        ...(permitted ? {} : { errorReason: "InternetDisconnected" }),
      }).catch((error) => {
        if (!closing) errors.push(error.message);
      });
    } else if (
      message.method === "Network.responseReceived" &&
      message.params.response.status >= 400 &&
      !message.params.response.url.includes("/api/monitor/")
    )
      errors.push(message.params.response);
    else if (message.method === "Network.requestWillBeSent") {
      requested.set(message.params.requestId, message.params.request.url);
      if (message.params.request.url.includes("/api/monitor/"))
        network.push(message.params.request.url);
    } else if (
      message.method === "Network.loadingFailed" &&
      !message.params.canceled
    )
      // A failed load reports its request id and no URL, so the failure is
      // recorded with the URL that id was sent to.
      errors.push({
        ...message.params,
        url: requested.get(message.params.requestId),
      });
  });
  socket.addEventListener("close", () => {
    for (const reply of pending.values()) {
      clearTimeout(reply.timer);
      reply.reject(new Error("The browser closed."));
    }
    pending.clear();
  });
  await send("Runtime.enable");
  await send("Page.enable");
  await send("Network.enable");
  await pinAuthorColors();
  if (deliveredURL)
    await send("Fetch.enable", { patterns: [{ urlPattern: "*" }] });
  // A document whose own script could not be fetched finishes loading with
  // nothing drawn, and nothing a later command asks of it can succeed. So
  // the page is ready once the application has drawn into its root, not
  // once navigation was asked for. A load that ends undrawn is discarded
  // and navigated again, a bounded number of times, with what it recorded
  // written to the error stream; a page that never draws is a startup
  // failure and not a ready browser. The root is asked for its children,
  // which needs no layout: layout can block for a long time while a cold
  // server compiles the stylesheet.
  const drawn = "!!document.getElementById('root')?.childElementCount";
  const reaches = async (expression, milliseconds) => {
    const until = Date.now() + milliseconds;
    while (Date.now() < until) {
      if (await evaluate(expression).catch(() => false)) return true;
      await delay(50);
    }
    return false;
  };
  const load = async () => {
    for (let attempt = 1; ; attempt += 1) {
      const before = errors.length;
      // Answered once the server has begun responding, which on a cold server
      // waits for its first compile: the document's own budget, not the ten
      // seconds an ordinary command gets.
      await send("Page.navigate", { url }, 45000);
      if (
        (await reaches("document.readyState === 'complete'", 45000)) &&
        (await reaches(drawn, 10000))
      )
        break;
      const recorded = errors
        .slice(before)
        .map((error) =>
          typeof error === "string"
            ? error
            : (error.errorText ?? `HTTP ${error.status} ${error.url}`),
        )
        .join(", ");
      const summary = recorded || "nothing was drawn";
      if (attempt === 3)
        throw new Error(`The monitor page did not load: ${summary}`);
      process.stderr.write(`page load ${attempt} discarded: ${summary}\n`);
      errors.splice(before);
      network.length = 0;
    }
  };
  await load();
  process.stdout.write(`${JSON.stringify({ ready: true })}\n`);
  const input = createInterface({ input: process.stdin });
  for await (const line of input) {
    try {
      const command = JSON.parse(line);
      let value;
      if (command.operation === "evaluate")
        value = await evaluate(command.expression);
      else if (command.operation === "wait") {
        const until = Date.now() + (command.timeout ?? 30000);
        while (Date.now() < until) {
          value = await evaluate(command.expression, until - Date.now());
          if (value) break;
          await delay(50);
        }
        if (!value)
          throw new Error(`Condition not reached: ${command.expression}`);
      } else if (command.operation === "resize") {
        value = await send("Emulation.setDeviceMetricsOverride", {
          width: command.width,
          height: command.height,
          deviceScaleFactor: 1,
          mobile: false,
        });
      } else if (command.operation === "screenshot") {
        const capture = await send("Page.captureScreenshot", {
          format: "png",
          captureBeyondViewport: false,
        });
        await writeFile(command.path, Buffer.from(capture.data, "base64"));
        value = command.path;
      } else if (command.operation === "memory") {
        // Let pending layout/tooltip callbacks release their temporary DOM refs.
        await evaluate(
          "new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))",
        );
        await delay(500);
        await send("HeapProfiler.collectGarbage");
        value = await send("Memory.getDOMCounters");
      } else if (command.operation === "background") {
        if (command.hidden) {
          const target = await send("Target.createTarget", {
            url: "about:blank",
          });
          backgroundTarget = target.targetId;
          await send("Target.activateTarget", { targetId: backgroundTarget });
        } else {
          if (backgroundTarget)
            await send("Target.closeTarget", { targetId: backgroundTarget });
          backgroundTarget = undefined;
          await send("Page.bringToFront");
        }
      } else if (command.operation === "retarget") {
        // One server and one browser serve a run of checks. Each check names
        // the status directory of the service it stands up and gets the page
        // loaded afresh against it, with nothing of the check before it left:
        // no page, no stored preference, no viewport, no recorded request.
        // The product's own settings are replaced whole, because the server
        // hands this process's environment to every helper it starts and a
        // setting left from the check before would point that helper at
        // directories this check does not own.
        for (const name of Object.keys(process.env))
          if (/^_?VAULTSPEC_RAG_/.test(name)) delete process.env[name];
        Object.assign(process.env, command.environment);
        if (backgroundTarget) {
          await send("Target.closeTarget", { targetId: backgroundTarget });
          backgroundTarget = undefined;
          await send("Page.bringToFront");
        }
        await send("Emulation.clearDeviceMetricsOverride");
        await pinAuthorColors();
        await send("Page.navigate", { url: "about:blank" }, 45000);
        await send("Storage.clearDataForOrigin", {
          origin: new URL(url).origin,
          storageTypes: "all",
        });
        errors.length = 0;
        network.length = 0;
        requested.clear();
        await load();
        value = true;
      } else if (command.operation === "evidence") value = { errors, network };
      else if (command.operation === "close") {
        closing = true;
        input.close();
        break;
      } else throw new Error("Unknown browser check operation.");
      process.stdout.write(`${JSON.stringify({ ok: true, value })}\n`);
    } catch (error) {
      process.stdout.write(
        `${JSON.stringify({ ok: false, message: error.message })}\n`,
      );
    }
  }
} finally {
  closing = true;
  if (socket?.readyState === WebSocket.OPEN) {
    await send("Browser.close").catch(() => {});
    socket.close();
  }
  if (browser && browser.exitCode === null) {
    await new Promise((resolve) => {
      const deadline = setTimeout(() => browser.kill(), 5000);
      browser.once("exit", () => {
        clearTimeout(deadline);
        resolve();
      });
    });
  }
  await server?.close();
  process.stdin.destroy();
}
