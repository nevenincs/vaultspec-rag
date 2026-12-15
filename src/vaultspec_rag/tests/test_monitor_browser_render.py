"""The monitor frontend in an installed browser over production local routes."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from tools.monitor.smoke import installed_browser

from ..job_models import JobSource
from ..jobs import record_finish, record_start
from .test_monitor_logs import monitor_http as monitor_http

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = pytest.mark.unit


#: Seconds a page load may take before it is a failure: debugger discovery and
#: up to three loads, each 45 s to be answered, 45 s for the document and 10 s
#: for its first draw.
_LOAD_SECONDS = 330.0


class Browser:
    """One driver process: a Vite server and an installed browser on its page."""

    def __init__(
        self,
        process: subprocess.Popen[str],
        answers: queue.Queue[str],
        diagnostics: Path,
    ) -> None:
        self.process = process
        self.answers = answers
        self.diagnostics = diagnostics

    def _answer(self, seconds: float) -> str:
        """Return the driver's next answer, or fail with what it wrote.

        A driver that has exited answers nothing more, so its exit ends the
        wait instead of the whole allowance being spent on it.
        """
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                return self.answers.get(timeout=1)
            except queue.Empty:
                if self.process.poll() is not None and self.answers.empty():
                    break
        written = self.diagnostics.read_text(encoding="utf-8", errors="replace")
        pytest.fail(f"The browser driver did not answer: {written}")

    def command(
        self, operation: str, *, answer_seconds: float = 60.0, **params: object
    ) -> object:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"operation": operation, **params}) + "\n")
        self.process.stdin.flush()
        answer = json.loads(self._answer(answer_seconds))
        assert answer["ok"], answer.get("message")
        return answer.get("value")

    def wait(self, expression: str) -> None:
        self.command(
            "wait", expression=f"document.body && ({expression})", timeout=45000
        )

    def evaluate(self, expression: str) -> object:
        return self.command("evaluate", expression=expression)

    def wait_ready(self) -> None:
        ready = json.loads(self._answer(_LOAD_SECONDS))
        assert ready["ready"] is True
        # innerText forces layout, which can block while Vite compiles Carbon's
        # stylesheet on a cold CI worker. Wait without requesting layout first.
        self.wait("document.readyState === 'complete'")

    def retarget(self, status_directory: Path) -> None:
        """Load the page afresh against the service *status_directory* names."""
        environment = {
            name: value
            for name, value in os.environ.items()
            if name.startswith(("VAULTSPEC_RAG_", "_VAULTSPEC_RAG_"))
        }
        # The monitor finds its service through the status directory, never
        # through a port it was handed.
        environment.pop("VAULTSPEC_RAG_PORT", None)
        environment["VAULTSPEC_RAG_STATUS_DIR"] = str(status_directory)
        self.command("retarget", answer_seconds=_LOAD_SECONDS, environment=environment)
        self.wait("document.readyState === 'complete'")

    def close(self) -> None:
        process = self.process
        if process.poll() is None and process.stdin:
            process.stdin.write('{"operation":"close"}\n')
            process.stdin.flush()
        try:
            process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            process.stdout.close()


def _start_browser(directory: Path) -> Browser:
    """Start the driver in *directory* and wait for its first page.

    It starts against a status directory that names no service; each test
    then points it at the one it stands up.
    """
    root = Path(__file__).resolve().parents[3]
    node = shutil.which("node")
    assert node is not None, "the enrolled monitor Node runtime is required"
    try:
        executable = str(installed_browser())
    except RuntimeError as error:
        pytest.skip(str(error))
    if not (root / "node_modules/vite").is_dir():
        pytest.skip("run just init-monitor before installed-browser checks")
    unserved = directory / "status"
    unserved.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment.pop("VAULTSPEC_RAG_PORT", None)
    environment["VAULTSPEC_RAG_STATUS_DIR"] = str(unserved)
    diagnostics = directory / "browser-errors.log"
    with diagnostics.open("a", encoding="utf-8") as errors:
        process = subprocess.Popen(
            [
                node,
                str(root / "dev/monitor-browser.mjs"),
                executable,
                str(directory / f"profile-{uuid.uuid4().hex}"),
            ],
            cwd=root,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    assert process.stdout is not None
    answers: queue.Queue[str] = queue.Queue()
    output = process.stdout

    def read_answers() -> None:
        for line in output:
            if line.startswith("{"):
                answers.put(line)

    threading.Thread(target=read_answers, daemon=True).start()
    browser = Browser(process, answers, diagnostics)
    try:
        browser.wait_ready()
    except BaseException:
        browser.close()
        raise
    return browser


class _SharedBrowser:
    """The one driver every test in this module renders through.

    Starting a server and a browser costs each test tens of seconds and the
    tests themselves a few, so the pair is started once and each test gets the
    page loaded afresh. A test that leaves the driver dead does not take the
    rest of the module with it: the next one starts another.
    """

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._browser: Browser | None = None

    def current(self) -> Browser:
        browser = self._browser
        if browser is None or browser.process.poll() is not None:
            if browser is not None:
                browser.close()
            browser = self._browser = _start_browser(self._directory)
        return browser

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
            self._browser = None


@pytest.fixture(scope="module")
def monitor_browser(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[_SharedBrowser]:
    shared = _SharedBrowser(tmp_path_factory.mktemp("monitor-browser"))
    try:
        yield shared
    finally:
        shared.close()


@pytest.fixture
def rendered_monitor(
    monitor_browser: _SharedBrowser, monitor_http: tuple[int, Path], tmp_path: Path
) -> Iterator[Browser]:
    browser = monitor_browser.current()
    browser.retarget(monitor_http[1])
    try:
        yield browser
    finally:
        if browser.process.poll() is None:
            try:
                body = browser.evaluate("document.body?.innerText")
                (tmp_path / "rendered-body.txt").write_text(str(body), encoding="utf-8")
                (tmp_path / "rendered-evidence.json").write_text(
                    json.dumps(browser.command("evidence")), encoding="utf-8"
                )
            except (AssertionError, BrokenPipeError, pytest.fail.Exception):
                pass


def _nav_item(label: str) -> str:
    """The navigation entry named *label*, in the sidebar or the bottom bar.

    Whichever the viewport shows. A collapsed sidebar names its entries by
    aria-label only, and the queue entry carries a count after its label.
    """
    return (
        '[...document.querySelectorAll(\'nav[aria-label="Primary navigation"] '
        'button, nav[aria-label="Mobile navigation"] button\')]'
        ".find(button => button.getBoundingClientRect().width > 0 && "
        "(button.getAttribute('aria-label') ?? button.textContent).trim()"
        f".startsWith({json.dumps(label)}))"
    )


#: Each page, with the region that is only on it.
_PAGES = {
    "Search": 'form[role="search"][aria-label="Search repositories and vault"]',
    "Status": 'section[aria-label="Service overview"]',
    "Queue": 'section[aria-label="Indexing queue"]',
}


def _open_page(browser: Browser, page: str) -> None:
    browser.wait(f"!!({_nav_item(page)})")
    browser.evaluate(f"{_nav_item(page)}.click()")
    browser.wait(f"{_nav_item(page)}?.getAttribute('aria-current') === 'page'")
    browser.wait(f"!!document.querySelector({json.dumps(_PAGES[page])})")


def _set_input(browser: Browser, selector: str, value: str) -> None:
    """Type into a controlled input the way a person's keystrokes reach React."""
    browser.wait(f"!!document.querySelector({json.dumps(selector)})")
    browser.evaluate(
        f"(() => {{ const input = document.querySelector({json.dumps(selector)}); "
        "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')"
        f".set.call(input, {json.dumps(value)}); "
        "input.dispatchEvent(new Event('input', { bubbles: true })); })()"
    )


def _select_theme(browser: Browser, theme: str) -> None:
    """Choose *theme* from the appearance menu the header or bottom bar offers."""
    trigger = (
        "[...document.querySelectorAll('button[aria-haspopup=\"menu\"]')]"
        ".find(button => ['Open menu', 'Open options menu']"
        ".includes(button.getAttribute('aria-label')) && "
        "button.getBoundingClientRect().width > 0)"
    )
    browser.wait(f"!!({trigger})")
    browser.evaluate(f"{trigger}.click()")
    browser.wait("!!document.querySelector('[role=menuitemradio]')")
    browser.evaluate(
        "[...document.querySelectorAll('[role=menuitemradio]')].find(item => "
        f"item.textContent.trim().toLowerCase() === {json.dumps(theme)}).click()"
    )
    browser.wait(
        f"localStorage.getItem('vaultspec-monitor-theme') === {json.dumps(theme)}"
    )
    if theme != "system":
        browser.wait(f"document.documentElement.dataset.theme === {json.dumps(theme)}")


#: The elements whose right edge lies past the viewport, widest first, each
#: with its tag, class and the start of its text.
_STICKING_OUT = (
    "[...document.querySelectorAll('body *')]"
    ".map(node => [node, node.getBoundingClientRect()])"
    ".filter(([, box]) => box.width > 0 && box.right > innerWidth + 0.5)"
    ".sort(([, a], [, b]) => b.right - a.right)"
    ".slice(0, 8)"
    ".map(([node, box]) => `${node.tagName.toLowerCase()}"
    ".${node.getAttribute('class') ?? ''} right=${Math.round(box.right)} "
    "width=${Math.round(box.width)} "
    "${(node.textContent ?? '').trim().slice(0, 40)}`)"
)


def _fits_viewport(browser: Browser) -> None:
    """Wait for the page to settle with nothing wider than its viewport.

    Waited for, not sampled once: a page is laid out at the browser's previous
    size for a frame or more after a resize. A page that keeps overflowing never
    settles, and the failure then names what sticks out.
    """
    try:
        browser.wait("document.documentElement.scrollWidth <= innerWidth")
    except AssertionError:
        widths = browser.evaluate("[document.documentElement.scrollWidth, innerWidth]")
        sticking_out = browser.evaluate(_STICKING_OUT)
        raise AssertionError(
            f"the page stays wider than its viewport {widths}: {sticking_out}"
        ) from None


def test_browser_wait_uses_its_deadline_for_renderer_commands(
    rendered_monitor: Browser,
) -> None:
    """A renderer response may exceed the ordinary command's ten-second limit."""
    rendered_monitor.wait(
        "new Promise(resolve => setTimeout(() => { "
        "window.monitorWaitFinished = true; resolve(true); }, 11000))"
    )
    assert rendered_monitor.evaluate("window.monitorWaitFinished") is True


@pytest.mark.parametrize("size", [(1440, 1000), (800, 900), (390, 844), (320, 740)])
def test_every_page_fits_its_viewport_with_a_queued_job(
    rendered_monitor: Browser,
    monitor_http: tuple[int, Path],
    size: tuple[int, int],
) -> None:
    """Each page is reachable at each size and nothing on it is wider than it.

    The queue holds a running job so its row, progress bar and options button
    are laid out too. Mutation it catches: a ``min-width: 2000px`` on ``body``
    fails the fit check on every size below 2000 pixels.
    """
    browser = rendered_monitor
    _, directory = monitor_http
    original = cast("list[int]", browser.evaluate("[innerWidth, innerHeight]"))
    job_id = record_start(JobSource.CODE, "tool", project_root=directory)
    try:
        browser.command("resize", width=size[0], height=size[1])
        for page in _PAGES:
            _open_page(browser, page)
            _fits_viewport(browser)
            assert browser.evaluate(
                "document.querySelector('main').getBoundingClientRect().top "
                ">= document.querySelector('header').getBoundingClientRect().bottom"
            ), f"the {page} page starts under the header"
        browser.wait(
            'document.querySelector(\'section[aria-label="Indexing queue"] '
            f"ol.queue-list')?.innerText.includes({json.dumps(directory.name)})"
        )
        _fits_viewport(browser)
        evidence = cast("dict[str, object]", browser.command("evidence"))
        assert evidence["errors"] == []
    finally:
        record_finish(job_id, result="completed")
        browser.command("resize", width=original[0], height=original[1])


def test_navigation_and_theme_changes_release_browser_resources(
    rendered_monitor: Browser,
) -> None:
    browser = rendered_monitor
    _open_page(browser, "Status")
    browser.evaluate("new Promise(resolve => setTimeout(resolve, 500))")
    original = int(
        cast("int", browser.evaluate("document.querySelectorAll('*').length"))
    )
    for theme in ("dark", "light", "system") * 4:
        _select_theme(browser, theme)
    current = int(
        cast("int", browser.evaluate("document.querySelectorAll('*').length"))
    )
    assert current <= original + 8, (original, current)
    _open_page(browser, "Queue")
    baseline = cast("dict[str, int]", browser.command("memory"))
    for _ in range(6):
        _open_page(browser, "Status")
        _open_page(browser, "Queue")
    retained = cast("dict[str, int]", browser.command("memory"))
    # A page that adds a document or window listener without removing it on
    # unmount retains one more per visit, which exceeds the listener bound.
    assert retained["nodes"] <= baseline["nodes"] + 40, (baseline, retained)
    assert retained["jsEventListeners"] <= baseline["jsEventListeners"] + 4


def _painted_theme(overview: str) -> str:
    """What the page paints for *overview* and what decides it, as one object.

    The background is the compared value; the rest says why it is that one: the
    theme attribute, the surface token it resolves from, and the media state the
    host reports.
    """
    return (
        "(() => { const root = document.documentElement; "
        f"const overview = document.querySelector({json.dumps(overview)}); "
        "return { background: getComputedStyle(overview).backgroundColor, "
        "theme: root.dataset.theme, "
        "surface: getComputedStyle(root).getPropertyValue('--surface-primary')"
        ".trim(), "
        "colorScheme: getComputedStyle(root).colorScheme, "
        "forcedColors: matchMedia('(forced-colors: active)').matches, "
        "systemDark: matchMedia('(prefers-color-scheme: dark)').matches }; })()"
    )


def _repainted_theme(overview: str) -> str:
    """How *overview* paints once style is recomputed, a frame passes and time does.

    A background that differs from the one just read means the first read was
    taken before the page settled; one that does not means the page paints it.
    """
    return (
        "(async () => { "
        f"const overview = document.querySelector({json.dumps(overview)}); "
        "const paint = () => ({ "
        "background: getComputedStyle(overview).backgroundColor, "
        "ownSurface: getComputedStyle(overview).getPropertyValue("
        "'--surface-primary').trim() }); "
        "const reflowed = (overview.getBoundingClientRect(), paint()); "
        "const frame = await Promise.race(["
        "new Promise(done => requestAnimationFrame(() => done(true))), "
        "new Promise(done => setTimeout(() => done(false), 2000))]); "
        "const afterFrame = paint(); "
        "await new Promise(done => setTimeout(done, 500)); "
        "return { className: overview.className, "
        "animations: overview.getAnimations().length, "
        "reflowed, frame, afterFrame, later: paint() }; })()"
    )


def _exited_process_record() -> str:
    exited = subprocess.Popen([sys.executable, "-c", "pass"])
    exited.wait(timeout=30)
    return json.dumps({"pid": exited.pid, "port": 1})


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(lambda: "{}", id="no-service-recorded"),
        pytest.param(_exited_process_record, id="recorded-process-exited"),
    ],
)
def test_offline_service_offers_start_and_the_page_follows_the_theme(
    rendered_monitor: Browser,
    monitor_http: tuple[int, Path],
    record: Callable[[], str],
    tmp_path: Path,
) -> None:
    """A service that is gone leaves the operator Start, whether it was stopped
    or died, and the overview follows the chosen theme.

    Mutations it catches: offering Start for no offline state, which fails the
    Start wait; and offering Pause or Restart to a service that is not there,
    which fails the absence check. A dark theme that paints the light surface
    fails the comparison of the two backgrounds; the driver renders with forced
    colors off, so a host in a high-contrast mode, which paints every
    background alike, cannot make the comparison pass or fail.
    """
    browser = rendered_monitor
    discovery = monitor_http[1] / "service.json"
    original = discovery.read_text(encoding="utf-8")
    overview = 'section[aria-label="Service overview"]'
    buttons = (
        f"[...document.querySelector({json.dumps(overview)})"
        ".querySelectorAll('button')]"
    )
    _open_page(browser, "Status")
    try:
        discovery.write_text(record(), encoding="utf-8")
        browser.wait(
            f"[...document.querySelectorAll({json.dumps(overview + ' h2')})]"
            ".some(heading => heading.textContent === 'Offline')"
        )
        browser.wait(
            f"{buttons}.some(button => button.textContent === 'Start' "
            "&& !button.disabled)"
        )
        assert browser.evaluate(
            f"{buttons}.every(button => !['Pause', 'Restart', 'Resume']"
            ".includes(button.textContent))"
        )
        _select_theme(browser, "dark")
        dark = cast("dict[str, object]", browser.evaluate(_painted_theme(overview)))
        dark["repainted"] = browser.evaluate(_repainted_theme(overview))
        _select_theme(browser, "light")
        light = cast("dict[str, object]", browser.evaluate(_painted_theme(overview)))
        if light["background"] == dark["background"]:
            browser.command("screenshot", path=str(tmp_path / "rendered-theme.png"))
        assert light["background"] != dark["background"], json.dumps(
            {"dark": dark, "light": light}
        )
    finally:
        discovery.write_text(original, encoding="utf-8")
    browser.wait(
        f"![...document.querySelectorAll({json.dumps(overview + ' h2')})]"
        ".some(heading => heading.textContent === 'Offline')"
    )


def test_queue_removes_only_the_selected_terminal_job(
    rendered_monitor: Browser, monitor_http: tuple[int, Path]
) -> None:
    """Mutation it catches: a row's menu acting on any job but its own leaves
    the selected job listed, which fails the wait for its row to go.
    """
    browser = rendered_monitor
    _, directory = monitor_http
    first = record_start(JobSource.CODE, "tool", project_root=directory / "first-job")
    second = record_start(
        JobSource.VAULT, "tool", project_root=directory / "second-job"
    )
    record_finish(first, result="first completed")
    record_finish(second, result="second completed")
    _open_page(browser, "Queue")
    options = 'button[aria-label="Options for {}"]'
    browser.wait(
        f"!!document.querySelector({json.dumps(options.format('second-job'))})"
    )
    browser.evaluate(
        f"document.querySelector({json.dumps(options.format('second-job'))}).click()"
    )
    browser.wait("!!document.querySelector('[role=menu]')")
    browser.evaluate(
        "[...document.querySelectorAll('[role=menuitem]')].find(item => "
        "item.textContent.trim() === 'Remove').click()"
    )
    browser.wait(f"!document.querySelector({json.dumps(options.format('second-job'))})")
    assert browser.evaluate(
        f"!!document.querySelector({json.dumps(options.format('first-job'))})"
    ), "removing one job must leave the other in the queue"
    result = browser.evaluate(
        "(async () => { const payload = await (await "
        "fetch('/api/monitor/jobs?limit=100',{headers:{Authorization:'Bearer '+"
        "sessionStorage.getItem('vaultspec-monitor-capability')}})).json(); return "
        "payload.jobs.map(job => job.id); })()"
    )
    assert first in cast("list[str]", result)
    assert second not in cast("list[str]", result)


def test_queue_details_follow_their_job_and_the_search_narrows_the_list(
    rendered_monitor: Browser, monitor_http: tuple[int, Path]
) -> None:
    """Mutation it catches: remounting the details dialog when the job changes
    state replaces the open element, which fails the identity assertion.
    """
    browser = rendered_monitor
    _, directory = monitor_http
    job_id = record_start(
        JobSource.CODE, "tool", project_root=directory / "watched-job"
    )
    _open_page(browser, "Queue")
    browser.wait("!!document.querySelector('button[aria-label^=\"watched-job, \"]')")
    browser.evaluate(
        "document.querySelector('button[aria-label^=\"watched-job, \"]').click()"
    )
    browser.wait("!!document.querySelector('[role=dialog]')")
    browser.evaluate(
        "window.openDetails = document.querySelector('[role=dialog]'); true"
    )
    record_finish(job_id, result="Indexing finished while open")
    browser.wait(
        "document.querySelector('[role=dialog]')"
        ".innerText.includes('Indexing finished while open')"
    )
    assert browser.evaluate(
        "window.openDetails === document.querySelector('[role=dialog]')"
    ), "Polling must not replace an open job's details"
    browser.evaluate(
        "document.querySelector('button[aria-label=\"Close watched-job\"]').click()"
    )
    browser.wait("!document.querySelector('[role=dialog]')")
    for index in range(12):
        other = record_start(
            JobSource.CODE, "tool", project_root=directory / f"project-{index:02}"
        )
        record_finish(other, result=f"Finished {index:02}")
    queue_rows = "document.querySelectorAll('ol.queue-list > li')"
    # Other tests' jobs may still be listed; only these thirteen are certain.
    browser.wait(f"{queue_rows}.length >= 13")
    _set_input(
        browser,
        'input[aria-label="Search queue by project, type, or status"]',
        "project-07",
    )
    browser.wait(f"{queue_rows}.length === 1")
    assert browser.evaluate(f"{queue_rows}[0].innerText.includes('project-07')")


def test_adding_a_folder_that_does_not_exist_is_refused_with_its_reason(
    rendered_monitor: Browser, monitor_http: tuple[int, Path]
) -> None:
    """Mutation it catches: clearing the field after a refusal fails the final
    assertion; the refusal text itself is asserted before it.
    """
    browser = rendered_monitor
    _, directory = monitor_http
    missing = str(directory / "no-such-folder")
    form = 'section[aria-label="Add project or worktree"]'
    field = 'input[aria-label="Project or worktree folder path"]'
    _open_page(browser, "Status")
    _set_input(browser, field, missing)
    browser.wait(
        f"[...document.querySelector({json.dumps(form)}).querySelectorAll('button')]"
        ".some(button => button.textContent === 'Add' && !button.disabled)"
    )
    browser.evaluate(
        f"[...document.querySelector({json.dumps(form)}).querySelectorAll('button')]"
        ".find(button => button.textContent === 'Add').click()"
    )
    browser.wait(
        f"document.querySelector({json.dumps(form + ' [role=alert]')})"
        "?.innerText.includes('This folder does not exist on disk.')"
    )
    assert browser.evaluate(f"document.querySelector({json.dumps(field)}).value") == (
        missing
    ), "a refused path stays in the field to be corrected"
