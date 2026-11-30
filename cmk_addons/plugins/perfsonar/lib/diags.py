"""Active check "perfSONAR services: pscheduler diags": pscheduler troubleshoot over the REST API.

Replaces `pscheduler troubleshoot --host HOST --stats` (run daily by the ETF psetf), which needs
the pScheduler client tools; the CheckMK image has none. The same steps, against the host's
pScheduler API (pscheduler-core/pscheduler-core/troubleshoot in perfsonar/pscheduler):

  1. the API answers                       GET /pscheduler/, /pscheduler/api
  2. the clock is synchronized             GET /pscheduler/clock        (WARN if not; troubleshoot: "not fatal")
  3. the API works                         GET archivers, contexts, tests, tools
  4. its services run, limits are fine     GET /pscheduler/status
  5. statistics                            GET /pscheduler/stat/...     (performance data)
  6. an idle test runs and is archived     POST /pscheduler/tasks (idle PT1S, two bitbucket archives),
                                           wait for the run, check the result and both archivings
Not done: troubleshoot's MTU measurement, which needs a local pScheduler on the checking side.

Nagios plugin output: one status line with performance data; below it, the lines
`pscheduler troubleshoot --host HOST --stats` prints, so what psetf shows is what a site admin sees
when running troubleshoot on the host. When the idle test fails, the run's diagnostics follow, as
troubleshoot shows them (`pscheduler result --diags --archivings`). Exit 0/1/2/3.
"""
import argparse
import datetime
import json
import socket
import sys
import time
from urllib.parse import urlsplit, urlunsplit

import requests

from cmk_addons.plugins.perfsonar.lib.agent import make_session

OK, WARN, CRIT, UNKNOWN = 0, 1, 2, 3
STATE_NAMES = ("OK", "WARNING", "CRITICAL", "UNKNOWN")
SERVICES = (("ticker", "Ticker"), ("scheduler", "Scheduler"), ("runner", "Runner"), ("archiver", "Archiver"))
# troubleshoot --stats: (label, stat path, metric name or None); a None path starts a section.
# The metric names are those graphed since the ETF psetf.
STATISTICS = (
    ("Archiving", None, None),
    ("Backlog", "archiving/backlog", "archiving_backlog"),
    ("Upcoming", "archiving/upcoming", None),
    ("HTTP Queue", None, None),
    ("Backlog", "http-queue/backlog", None),
    ("Length", "http-queue/length", None),
    ("Runs", None, None),
    ("Pending", "runs/pending", "runs_pending"),
    ("On Deck", "runs/on-deck", None),
    ("Running", "runs/running", "runs_running"),
    ("Cleanup", "runs/cleanup", None),
    ("Finished", "runs/finished", "runs_finished"),
    ("Overdue", "runs/overdue", "runs_overdue"),
    ("Missed", "runs/missed", "runs_missed"),
    ("Failed", "runs/failed", "runs_failed"),
    ("Preempted", "runs/preempted", None),
    ("Non-Starting", "runs/nonstart", "runs_nonstart"),
)
IDLE_TASK = {
    "schema": 1,
    "test": {"type": "idle", "spec": {"schema": 1, "duration": "PT1S"}},
    "schedule": {},
    "archives": [{"archiver": "bitbucket", "data": {}, "transform": {"script": "."}, "ttl": "PT1M"},
                 {"archiver": "bitbucket", "data": {}, "transform": {"script": "."}, "ttl": "PT1M"}],
}


# a missing idle test result is asked for again every RESULT_RETRY_SECONDS, RESULT_RETRIES times
RESULT_RETRIES, RESULT_RETRY_SECONDS = 12, 5


class Failed(Exception):
    """A fatal finding: the check ends CRITICAL with this message (and the run's diagnostics, if any)."""

    def __init__(self, message, diagnostics=None):
        Exception.__init__(self, message)
        self.diagnostics = diagnostics or []


class Narrator(object):
    """troubleshoot's progress lines: "  Checking services... Ticker... Scheduler... OK." """

    def __init__(self):
        self.lines, self.current = [], None

    def start(self, text):
        self.flush()
        self.current = "  %s..." % text

    def progress(self, text=None):
        self.current = (self.current or "") + ("." if text is None else " %s..." % text)

    def ok(self, message="OK."):
        self.lines.append("%s %s" % (self.current or "", message))
        self.current = None

    def failed(self):
        if self.current is not None:
            self.lines.append(self.current + " Failed.")
            self.current = None

    def line(self, text):
        self.flush()
        self.lines.append(text)

    def flush(self):
        if self.current is not None:
            self.lines.append(self.current)
            self.current = None


def ago(when, now=None):
    """'10 seconds ago' / 'in 5 hours', as troubleshoot (babel's format_timedelta) words it."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    seconds = (when - now).total_seconds()
    size = abs(seconds)
    for unit, length in (("year", 365 * 86400), ("month", 30 * 86400), ("week", 7 * 86400), ("day", 86400),
                         ("hour", 3600), ("minute", 60), ("second", 1)):
        if size >= length * 0.85 or unit == "second":
            count = max(1, int(round(size / length)))
            text = "%d %s%s" % (count, unit, "" if count == 1 else "s")
            return ("in " + text) if seconds > 0 else (text + " ago")


class API(object):
    """GETs and POSTs to one host's pScheduler API over HTTPS.

    By host name, so TLS carries the name (SNI) and Host matches it, as troubleshoot does: some
    toolkits answer 421 Misdirected Request without SNI (ps-bandwidth.hepnetcanada.ca). The address
    family is pinned to the one pick_address found working (see there)."""

    def __init__(self, host, address, session, deadline, timeout=30):
        self.host, self.address, self.session, self.deadline, self.timeout = host, address, session, deadline, timeout
        self.base = "https://%s/pscheduler" % host
        pin_family(address)

    def _url(self, path_or_url):
        if path_or_url.startswith("http"):            # an href the server returned: keep its path, use our address
            parts = urlsplit(path_or_url)
            return urlunsplit(("https", urlsplit(self.base).netloc, parts.path, parts.query, ""))
        return self.base + path_or_url

    def _timeout(self, read=None):
        left = self.deadline - time.time()
        if left < 1:
            raise Failed("Gave up: the check's time limit was reached")
        return (min(15, left), min(read or self.timeout, left))

    def get(self, path_or_url, params=None, json_body=True):
        # wait-merged: the server holds the answer until the run's result is in, so allow the time left
        read = self.deadline - time.time() if (params or {}).get("wait-merged") else None
        r = self.session.get(self._url(path_or_url), params=params, headers={"Host": self.host},
                             timeout=self._timeout(read), verify=False)
        return r.status_code, (_json(r) if json_body else r.text)

    def post(self, path, body):
        r = self.session.post(self._url(path), data=json.dumps(body), timeout=self._timeout(), verify=False,
                              headers={"Host": self.host, "Content-Type": "application/json"})
        return r.status_code, _json(r)


def pick_address(host, port=443, timeout=5):
    """The first of the host's addresses that accepts a connection on `port`, IPv6 first.

    troubleshoot connects by name, and on the dual-stack psetf host the resolver prefers IPv6, so a
    host whose 443 is filtered on IPv4 still answers there (psonar7.fnal.gov, Nov 2026). In the
    CheckMK container IPv6 goes through NAT from a private address, and the resolver then puts IPv4
    first, costing a timeout per request; so pick once, IPv6 first, and stay on that address.
    Falls back to the name itself when nothing connects (the request then reports the error)."""
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return host
    ordered = [i for i in infos if i[0] == socket.AF_INET6] + [i for i in infos if i[0] == socket.AF_INET]
    seen = set()
    for family, _t, _p, _c, sockaddr in ordered:
        if sockaddr[0] in seen:
            continue
        seen.add(sockaddr[0])
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(sockaddr)
            return sockaddr[0]
        except OSError:
            continue
        finally:
            s.close()
    return host


def pin_family(address):
    """Make urllib3 resolve names to the family of `address` only (one host per check process)."""
    try:
        import urllib3.util.connection as connection
    except ImportError:  # pragma: no cover
        return
    if ":" in address:
        connection.allowed_gai_family = lambda: socket.AF_INET6
    elif address.replace(".", "").isdigit():
        connection.allowed_gai_family = lambda: socket.AF_INET


def _json(r):
    try:
        return r.json()
    except ValueError:
        return r.text.strip()


def _iso(text):
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def check(api, quick=False, notes=None, perf=None, sleep=None):
    """Run the steps; returns the (state, summary). Fatal findings raise Failed.
    `notes` is a Narrator, which collects troubleshoot's lines."""
    sleep = sleep or time.sleep
    say = notes if notes is not None else Narrator()
    perf = perf if perf is not None else []
    state = OK

    say.start("Looking for pScheduler")
    status, root = api.get("/", json_body=False)
    if status != 200:
        raise Failed("pScheduler API not answering (HTTP %s)" % status)
    say.ok()

    say.start("Fetching API level")
    status, level = api.get("/api")
    if status != 200:
        raise Failed("Unable to fetch the API level (HTTP %s)" % status)
    say.ok(str(level))

    say.start("Checking clock")
    status, clock = api.get("/clock")
    if status != 200 or not isinstance(clock, dict):
        raise Failed("Unable to check the clock (HTTP %s)" % status)
    if clock.get("synchronized"):
        say.ok()
    else:
        state = WARN
        say.ok("Unsynchronized (Not considered fatal)")

    say.start("Exercising API")
    for endpoint in ("archivers", "contexts", "tests", "tools"):
        say.progress(endpoint.capitalize())
        status, _body = api.get("/" + endpoint)
        if status != 200:
            raise Failed("API endpoint /%s failed (HTTP %s)" % (endpoint, status))
    say.ok()

    say.start("Fetching service status")
    status, server = api.get("/status")
    if status != 200 or not isinstance(server, dict):
        raise Failed("Server did not provide full status (HTTP %s)" % status)
    say.ok()
    say.start("Checking services")
    if server.get("services") is None:
        raise Failed("Server did not provide service status")
    for key, name in SERVICES:
        say.progress(name)
        service = server["services"].get(key)
        if service is None:
            raise Failed("pScheduler did not report status for the %s service" % name)
        if service.get("overdue") is not None:
            raise Failed("The %s service does not appear to be running" % name)
    say.ok()
    limits = server.get("limits")
    if isinstance(limits, dict):
        say.start("Checking limits")
        if not limits.get("ok", False):
            raise Failed("Limit configuration: %s" % limits.get("error", "Unspecified error"))
        say.ok()
    if isinstance(server.get("runs"), dict):
        for key, label in (("last-scheduled", "Last run scheduled"), ("last-finished", "Last run completed")):
            say.start(label)
            last = server["runs"].get(key)
            try:
                say.ok(ago(_iso(last)) if last else "Never")
            except ValueError:
                say.ok(str(last))

    say.line("  Server Statistics:")
    width = max(len(label) for label, path, _m in STATISTICS if path)
    for label, path, metric in STATISTICS:
        if path is None:
            say.line("    %s" % label)
            continue
        status, value = api.get("/stat/" + path, json_body=False)
        value = str(value).strip() if status == 200 else "N/A"
        say.line("      %s %s... %6s" % (label, "." * (width - len(label)), value))
        if metric and status == 200:
            try:
                perf.append((metric, int(value)))
            except ValueError:
                pass

    if quick:
        return state, "pScheduler appears to be functioning normally (no idle test)"

    started = time.time()
    say.start("Idle test")
    status, task_url = api.post("/tasks", IDLE_TASK)
    if status != 200 or not isinstance(task_url, str):
        raise Failed("Failed to post the idle test task (HTTP %s: %s)" % (status, str(task_url)[:200]))
    status, task = api.get(task_url, params={"detail": True})
    first_run = ((task or {}).get("detail") or {}).get("first-run-href") if isinstance(task, dict) else None
    if status != 200 or not first_run:
        raise Failed("Server returned incomplete data for the idle test task (HTTP %s)" % status)
    say.progress()
    status, run = api.get(first_run)
    if status == 404:
        raise Failed("The server never scheduled the idle test; it is too busy or pscheduler-scheduler has a problem")
    if status != 200 or not isinstance(run, dict) or "end-time" not in run or "result-href" not in run:
        raise Failed("Error getting the idle test's run (HTTP %s)" % status)
    wait = (_iso(run["end-time"]) - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    say.progress("%d seconds" % max(0, wait))
    if wait > 0:
        if time.time() + wait > api.deadline:
            raise Failed("The idle test is scheduled too late (%.0f s from now)" % wait)
        sleep(wait)
    status, run = api.get(first_run, params={"wait-merged": True})
    if status == 404:
        raise Failed("The idle test was scheduled but not run; check that pscheduler-runner is running")
    if status != 200 or not isinstance(run, dict):
        raise Failed("Error while waiting for the idle test (HTTP %s)" % status)
    say.progress(run.get("state-display") or "?")
    status, result = api.get(run["result-href"], params={"wait-merged": True})
    # a 404 here can be a result not yet in, although the run was merged: ask again for a while
    # (staging, 28 Nov 2026: 20 hosts failed this way when 258 checks ran at once; each passed alone)
    for _attempt in range(RESULT_RETRIES):
        if status != 404 or time.time() + RESULT_RETRY_SECONDS >= api.deadline:
            break
        sleep(RESULT_RETRY_SECONDS)
        status, result = api.get(run["result-href"], params={"wait-merged": True})
    if status != 200 or not isinstance(result, dict):
        _status, latest = api.get(first_run)
        run_state = latest.get("state-display") if isinstance(latest, dict) else None
        raise Failed("The idle test did not produce a result (HTTP %s, run state: %s)"
                     % (status, run_state or "unknown"), run_diagnostics(api, first_run, latest))
    if not result.get("succeeded"):
        raise Failed("The idle test failed to run properly (%s)" % (run.get("state-display") or "no state"),
                     run_diagnostics(api, first_run))

    say.progress("Checking archiving")
    wanted, done = len(IDLE_TASK["archives"]), 0
    end = time.time() + 5
    archived = []
    while True:
        status, run = api.get(first_run)
        if status != 200 or not isinstance(run, dict):
            raise Failed("Unable to fetch the archiving status (HTTP %s)" % status)
        archivings = run.get("archivings") or []
        done = sum(1 for a in archivings if a.get("completed", a.get("archived", False)))
        archived = [a for a in archivings if a.get("archived", False)]
        if done >= wanted or time.time() >= end:
            break
        sleep(1)
    if done < wanted:
        raise Failed("Archiving of the idle test never completed")
    if len(archived) < wanted:
        raise Failed("One or more archivings of the idle test failed", run_diagnostics(api, first_run, run))
    say.ok()
    perf.append(("idle_test_seconds", round(time.time() - started, 1)))
    return state, "pScheduler appears to be functioning normally"


def _indent(text, prefix="  "):
    return [prefix + line for line in str(text).strip().splitlines()]


def run_diagnostics(api, run_url, run=None, limit=40):
    """What `pscheduler result --diags --archivings RUN` shows for a failed run, at most `limit` lines."""
    if not isinstance(run, dict):
        try:
            status, run = api.get(run_url)
        except (requests.exceptions.RequestException, Failed):
            return []
        if status != 200 or not isinstance(run, dict):
            return []
    out = []
    state = run.get("state")
    if state == "nonstart":
        out.append("Run never started: %s" % (run.get("errors") or "No reason provided."))
    elif state in ("pending", "on-deck", "running", "cleanup"):
        out.append("Run has not completed.")
    elif state in ("overdue", "missed", "preempted"):
        out.append("Run did not complete: %s" % run.get("state-display"))
    merged = run.get("result-merged")
    if isinstance(merged, dict) and not merged.get("succeeded", False):
        for key, title in (("error", "Error"), ("diags", "Diagnostics")):
            if merged.get(key):
                out += ["", "%s:" % title] + _indent(merged[key])
    if run.get("limit-diags"):
        out += ["", "Limit system diagnostics for this run:"] + _indent(run["limit-diags"])
    for number, part in enumerate(run.get("result-full") or []):
        for key, title in (("error", "Error"), ("diags", "Diagnostics")):
            if isinstance(part, dict) and part.get(key):
                out += ["", "%s from participant %d:" % (title, number)] + _indent(part[key])
    archivings = run.get("archivings") or []
    if archivings:
        out += ["", "Archivings:"]
        for archiving in archivings:
            spec = archiving.get("spec") or {}
            out.append("  To %s, %s" % (spec.get("label") or spec.get("archiver") or "archiver",
                                         "Finished" if archiving.get("archived") else "Unfinished"))
            for attempt in archiving.get("diags") or []:
                stdout = attempt.get("stdout") if isinstance(attempt.get("stdout"), dict) else {}
                text = stdout.get("error") if attempt.get("return-code") == 0 else attempt.get("stderr")
                out.append("    %-25s %s" % (attempt.get("time", ""), text or "Succeeded"))
    if len(out) > limit:
        out = out[:limit] + ["(%d more lines)" % (len(out) - limit)]
    return out


def run(host, timeout=30, limit=240, quick=False, session=None, address=None):
    """(exit code, output) for one host."""
    host = host.strip().lower()
    address = address or pick_address(host)
    api = API(host, address, session or make_session(), time.time() + limit, timeout)
    say, perf, diagnostics = Narrator(), [], []
    for text in ("Performing basic troubleshooting of %s." % host, "", "%s:" % host, ""):
        say.line(text)
    say.start('Checking that host "%s" resolves' % host)
    say.ok(address if address != host else "Not resolvable or nothing answers on port 443")
    try:
        state, summary = check(api, quick, say, perf)
    except Failed as e:
        state, summary, diagnostics = CRIT, str(e), e.diagnostics
    except requests.exceptions.RequestException as e:
        state, summary = CRIT, "Error connecting to the pScheduler API (%s)" % e
    if state == CRIT:
        say.failed()
    say.flush()
    lines = say.lines + [""] + ([summary + "."] if state == CRIT else ["pScheduler appears to be functioning normally."])
    if diagnostics:
        lines += [""] + diagnostics
    perfdata = " ".join("%s=%s" % (k, v) for k, v in perf)
    return state, "%s%s\n%s" % (summary, (" | " + perfdata) if perfdata else "", "\n".join(lines))


def main(argv=None, out=sys.stdout):
    ap = argparse.ArgumentParser(description="pscheduler troubleshoot over the REST API (Nagios plugin)")
    ap.add_argument("host")
    ap.add_argument("--timeout", type=float, default=30, help="per request (seconds)")
    ap.add_argument("--limit", type=float, default=240, help="for the whole check (seconds)")
    ap.add_argument("--quick", action="store_true", help="skip the idle test")
    args = ap.parse_args(argv)
    state, output = run(args.host, args.timeout, args.limit, args.quick)
    out.write(output + "\n")
    return state


if __name__ == "__main__":
    sys.exit(main())
