"""Tests for the pscheduler diags active check (troubleshoot over the REST API), with a fake server."""
import datetime
import json
import os
import sys

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from cmk_addons.plugins.perfsonar.lib import diags  # noqa: E402

HOST = "ps.example.org"


class Response(object):
    def __init__(self, status, body):
        self.status_code = status
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        return json.loads(self.text)


class FakePScheduler(object):
    """A pScheduler API at https://192.0.2.10/pscheduler; `broken` names a fault to simulate."""

    def __init__(self, broken=None):
        self.broken, self.posted, self.requests = broken, [], []
        self.result_404s = {"result-late": 2, "result-never": 10 ** 6}.get(broken, 0)
        self.end = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)).isoformat()

    def _route(self, method, url, params=None, body=None):
        path = url.split("/pscheduler", 1)[1] if "/pscheduler" in url else url
        self.requests.append((method, url))
        if self.broken == "down":
            raise requests.exceptions.ConnectionError("refused")
        if method == "POST" and path == "/tasks":
            self.posted.append(body)
            return Response(200, "https://%s/pscheduler/tasks/t1" % HOST)
        routes = {
            "/": Response(200, "This is the pScheduler API server on %s." % HOST),
            "/api": Response(200, 5),
            "/clock": Response(200, {"synchronized": self.broken != "clock"}),
            "/archivers": Response(200, []), "/contexts": Response(200, []),
            "/tests": Response(200, []), "/tools": Response(200, []),
            "/status": Response(200, {"services": {s: {"overdue": "PT5M" if (self.broken == "runner" and s == "runner")
                                                       else None} for s, _n in diags.SERVICES},
                                      "limits": {"ok": True}, "runs": {"last-finished": "2026-11-27T16:00:00Z"}}),
            "/tasks/t1": Response(200, {"detail": {"first-run-href": "https://%s/pscheduler/tasks/t1/runs/r1" % HOST}}),
            "/tasks/t1/runs/r1": Response(200, {
                "end-time": self.end, "result-href": "https://%s/pscheduler/tasks/t1/runs/r1/result" % HOST,
                "state-display": "Finished", "state": "finished",
                "result-full": [{"succeeded": False, "error": "idle: no such tool"}] if self.broken == "idle-fails" else None,
                "archivings": [{"completed": True, "archived": self.broken != "archive"},
                               {"completed": True, "archived": True}]}),
            "/tasks/t1/runs/r1/result": Response(200, {"succeeded": self.broken != "idle-fails"}),
        }
        if path == "/tasks/t1/runs/r1/result" and self.result_404s:
            self.result_404s -= 1
            return Response(404, "not found")
        if path.startswith("/stat/"):
            return Response(200, "7")
        return routes.get(path, Response(404, "not found"))

    def get(self, url, params=None, headers=None, timeout=None, verify=None):
        assert headers["Host"] == HOST and url.startswith("https://%s/" % HOST)   # by name: SNI and Host match
        return self._route("GET", url, params)

    def post(self, url, data=None, headers=None, timeout=None, verify=None):
        return self._route("POST", url, body=json.loads(data))


def run(broken=None, quick=False, monkeypatch=None):
    server = FakePScheduler(broken)
    if monkeypatch:                                    # no real waiting in the result retries
        monkeypatch.setattr(diags.time, "sleep", lambda seconds: None)
    state, output = diags.run(HOST, quick=quick, session=server, address="192.0.2.10")
    return state, output, server


def test_a_healthy_host_passes_with_an_idle_test_and_statistics():
    state, output, server = run()
    first = output.splitlines()[0]
    assert state == diags.OK and first.startswith("pScheduler appears to be functioning normally |")
    assert "runs_pending=7" in first and "idle_test_seconds=" in first
    assert "  Idle test.... 0 seconds... Finished... Checking archiving... OK." in output
    assert server.posted[0]["test"]["type"] == "idle" and len(server.posted[0]["archives"]) == 2
    assert all(u.startswith("https://%s/" % HOST) for _m, u in server.requests)   # hrefs kept on the name


def test_the_picked_address_family_is_pinned():
    import urllib3.util.connection as connection
    run()                                              # address 192.0.2.10
    assert connection.allowed_gai_family() == diags.socket.AF_INET
    diags.pin_family("2001:db8::10")
    assert connection.allowed_gai_family() == diags.socket.AF_INET6


def test_an_unsynchronized_clock_is_a_warning():
    state, output, _ = run("clock")
    assert state == diags.WARN and "  Checking clock... Unsynchronized (Not considered fatal)" in output


def test_a_stopped_service_is_critical():
    state, output, _ = run("runner")
    assert state == diags.CRIT and output.startswith("The Runner service does not appear to be running")
    # troubleshoot's lines, up to the failing step
    assert "  Checking services... Ticker... Scheduler... Runner... Failed." in output.splitlines()
    assert output.splitlines()[-1] == "The Runner service does not appear to be running."


def test_the_details_are_the_lines_troubleshoot_prints():
    _state, output, _ = run()
    lines = output.splitlines()[1:]
    assert lines[:4] == ["Performing basic troubleshooting of %s." % HOST, "", "%s:" % HOST, ""]
    for line in ('  Checking that host "%s" resolves... 192.0.2.10' % HOST,
                 "  Looking for pScheduler... OK.",
                 "  Fetching API level... 5",
                 "  Checking clock... OK.",
                 "  Exercising API... Archivers... Contexts... Tests... Tools... OK.",
                 "  Fetching service status... OK.",
                 "  Checking services... Ticker... Scheduler... Runner... Archiver... OK.",
                 "  Checking limits... OK.",
                 "  Last run scheduled... Never",
                 "  Server Statistics:",
                 "    Runs",
                 "      Non-Starting ...      7"):
        assert line in lines, line
    assert any(l.startswith("  Last run completed... ") and l.endswith(" ago") for l in lines)
    assert lines[-2:] == ["", "pScheduler appears to be functioning normally."]


def test_a_failed_idle_test_shows_the_run_diagnostics():
    state, output, _ = run("idle-fails")
    assert state == diags.CRIT and output.startswith("The idle test failed to run properly")
    assert "  Idle test.... 0 seconds... Finished... Failed." in output.splitlines()
    assert "Error from participant 0:" in output and "  idle: no such tool" in output


def test_ago_words_like_troubleshoot():
    now = datetime.datetime(2026, 11, 30, 12, 0, tzinfo=datetime.timezone.utc)
    assert diags.ago(now - datetime.timedelta(seconds=10), now) == "10 seconds ago"
    assert diags.ago(now + datetime.timedelta(hours=5), now) == "in 5 hours"
    assert diags.ago(now - datetime.timedelta(minutes=1), now) == "1 minute ago"


def test_a_failed_archiving_is_critical():
    state, output, _ = run("archive")
    assert state == diags.CRIT and output.startswith("One or more archivings of the idle test failed")


def test_an_unreachable_api_is_critical():
    state, output, _ = run("down")
    assert state == diags.CRIT and output.startswith("Error connecting to the pScheduler API")


def test_quick_skips_the_idle_test():
    state, output, server = run(quick=True)
    assert state == diags.OK and "no idle test" in output and not server.posted


def test_pick_address_prefers_ipv6_and_skips_closed_addresses(monkeypatch):
    infos = [(diags.socket.AF_INET, 1, 6, "", ("192.0.2.10", 443)),
             (diags.socket.AF_INET6, 1, 6, "", ("2001:db8::10", 443, 0, 0))]
    monkeypatch.setattr(diags.socket, "getaddrinfo", lambda *a, **k: infos)
    tried = []

    class Sock(object):
        def __init__(self, family, kind):
            self.family = family

        def settimeout(self, t):
            pass

        def connect(self, sockaddr):
            tried.append(sockaddr[0])
            if sockaddr[0] == closed[0]:
                raise OSError("filtered")

        def close(self):
            pass

    monkeypatch.setattr(diags.socket, "socket", Sock)
    closed = ["none"]
    assert diags.pick_address(HOST) == "2001:db8::10" and tried == ["2001:db8::10"]
    closed[0], tried[:] = "2001:db8::10", []
    assert diags.pick_address(HOST) == "192.0.2.10" and tried == ["2001:db8::10", "192.0.2.10"]


def result_requests(server):
    return sum(1 for _m, u in server.requests if u.endswith("/runs/r1/result"))


def test_a_late_result_is_asked_for_again(monkeypatch):
    state, output, server = run("result-late", monkeypatch=monkeypatch)
    assert state == diags.OK and output.startswith("pScheduler appears to be functioning normally")
    assert result_requests(server) == 3


def test_a_result_that_never_comes_is_critical_with_the_run_state(monkeypatch):
    state, output, server = run("result-never", monkeypatch=monkeypatch)
    assert state == diags.CRIT
    assert output.startswith("The idle test did not produce a result (HTTP 404, run state: Finished)")
    assert result_requests(server) == 1 + diags.RESULT_RETRIES
