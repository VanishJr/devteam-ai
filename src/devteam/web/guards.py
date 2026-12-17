"""Guards of the form that starts a run, because a run costs money.

- `refuse_foreign_origin`: no other website may submit a form to the dashboard. A browser
  names the website a form was sent from in the `Origin` header, and it must be the
  dashboard itself.
- `Submissions`: a form that is submitted twice, for example by a double click, starts one
  run. Both requests get the answer of that run.

`create_app` uses the first one for every route, so a new route is covered as well. It also
refuses host names the dashboard is not served under, or a website could point its own name
at this computer and pass as the dashboard.

Requirements (docs/requirements.md): F1, F15.
"""

from collections.abc import Callable
from concurrent.futures import Future
from threading import Lock
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from devteam.orchestrator.engine import RunInterruptedError

READING_METHODS = ("GET", "HEAD")


def refuse_foreign_origin(request: Request) -> None:
    """Answer 403 to a request that changes something and comes from another website.

    A request without an `Origin` header passes: browsers always send one with a form, so
    it comes from a tool such as curl.
    """
    origin = request.headers.get("origin")
    if request.method in READING_METHODS or origin is None:
        return
    if urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(status_code=403, detail="This form was sent from another website.")


class Submissions:
    """The submitted forms that started a run, so that none of them starts a second one."""

    def __init__(self) -> None:
        """Start with no submission."""
        self._lock = Lock()
        self._runs: dict[tuple[str, str], Future[str]] = {}

    def start_once(self, form_id: str, task: str, start: Callable[[], str]) -> str:
        """Call `start` for a new submission and return its run id.

        A submission is the id of a form page plus the task. The same one again waits for
        the first and returns the same run id, or raises the same error. The task is part
        of it because the browser's Back button shows the old form page: an edited task
        is a new submission. A submission that failed before there was a run is forgotten,
        so it can be repeated. An interrupted run counts as started: reloading its error
        page must not start, and pay for, a second one.
        """
        key = (form_id, task)
        with self._lock:
            run = self._runs.get(key)
            is_new = run is None
            if run is None:
                run = self._runs[key] = Future()
        if is_new:
            try:
                run.set_result(start())
            except BaseException as error:
                if not isinstance(error, RunInterruptedError):
                    with self._lock:
                        del self._runs[key]
                run.set_exception(error)
        return run.result()
