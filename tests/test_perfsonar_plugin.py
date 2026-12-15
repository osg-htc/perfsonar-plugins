"""Tests for the CheckMK perfSONAR special agent and its check logic (no CheckMK, no network)."""
import io
import json
import os
import sys

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from cmk_addons.plugins.perfsonar.lib import agent, checks  # noqa: E402

SUMMARY = {
    "templates": ["https://psconfig.aglt2.org/pub/auto/ps.example.org"],
    "host_memory": 16, "is_vm": 0, "cpus": 2, "cpu_cores": 8, "cpu_speed": 2400,
    "external_address": {"dns_name": "ps.example.org", "mtu": 9000, "speed": 10000000000,
                         "ipv4_address": "192.0.2.10", "ipv6_address": "2001:db8::10"},
}


class FakeResponse(object):
    def __init__(self, status, text):
        self.status_code, self.text = status, text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError("HTTP %s" % self.status_code)


class FakeSession(object):
    """Answers by path; http:// fails when `http_down`, https:// when `https_down`."""

    def __init__(self, pages, http_down=False, down=False, https_down=False):
        self.pages, self.http_down, self.down, self.https_down, self.calls = pages, http_down, down, https_down, []

    def get(self, url, timeout=None, headers=None, verify=None):
        self.calls.append((url, headers.get("Host"), verify))
        if self.down or (self.http_down and url.startswith("http://")) or \
                (self.https_down and url.startswith("https://")):
            raise requests.exceptions.ConnectionError("refused")
        path = url.split("/", 3)[3]
        if "/" + path not in self.pages:
            return FakeResponse(404, "")
        return FakeResponse(200, self.pages["/" + path])


def pages(summary=SUMMARY):
    p = {agent.SUMMARY_PATH: json.dumps(summary)}
    p.update({"/pscheduler/stat/runs/" + s: str(i) for i, s in enumerate(agent.PSCHEDULER_STATES)})
    p["/pscheduler/stat/archiving/backlog"] = "42"
    return p


def sections(output):
    out, name = {}, None
    for line in output.splitlines():
        if line.startswith("<<<"):
            name = line.strip("<>").split(":")[0]
        else:
            out[name] = json.loads(line)
    return out


def run_agent(session, tmp_path, host="PS.example.org"):
    buf = io.StringIO()
    agent.target = lambda h: "192.0.2.10"
    agent.dns_names = lambda h, a: ["alias.example.org"]
    agent.main([host, "--spool", str(tmp_path)], out=buf, session=session)
    return sections(buf.getvalue())


def test_agent_uses_https_and_reports_both_sections(tmp_path):
    session = FakeSession(pages(), http_down=True)
    s = run_agent(session, tmp_path)
    assert s["perfsonar_summary"]["ok"] and s["perfsonar_summary"]["url"].startswith("https://192.0.2.10/")
    # https first: testpoint.json (404 here), summary, exporter and node_exporter (none here), the pScheduler statistics
    assert len(session.calls) == 12 and not any(u.startswith("http://") for u, _h, _v in session.calls)
    assert s["perfsonar_pscheduler"]["stats"] == {"pending": 0, "running": 1, "overdue": 2, "missed": 3,
                                                  "failed": 4, "nonstart": 5, "finished": 6, "archiver_backlog": 42}
    assert all(h == "ps.example.org" and v is False for _u, h, v in session.calls)   # Host header, no verify
    spooled = json.load(open(str(tmp_path / "ps.example.org.json")))
    assert spooled["host"] == "ps.example.org" and spooled["data"]["cpus"] == 2
    assert s["perfsonar_summary"]["names"] == ["alias.example.org"]


def test_an_http_only_host_is_asked_over_http_after_one_https_try(tmp_path):
    session = FakeSession(pages(), https_down=True)
    s = run_agent(session, tmp_path)
    assert s["perfsonar_summary"]["scheme"] == "http" and s["perfsonar_pscheduler"]["ok"]
    https = [u for u, _h, _v in session.calls if u.startswith("https://")]
    assert len(https) == 5                  # testpoint.json, summary, exporter and node_exporter (https only), first pScheduler request


def test_https_uses_classic_tls_groups():
    ctx = agent.classic_tls_context()
    assert ctx.verify_mode == agent.ssl.CERT_NONE and not ctx.check_hostname
    adapter = agent.make_session().get_adapter("https://192.0.2.10/")
    assert isinstance(adapter, agent.ClassicTLSAdapter)


def test_the_deadline_stops_the_run():
    budget = agent.Budget(0)
    s = agent.summary_section("ps.example.org", "192.0.2.10", 60, FakeSession(pages()), budget)
    assert not s["ok"] and "deadline" in s["error"]


def test_agent_reports_an_unreachable_host_without_spooling(tmp_path):
    session = FakeSession(pages(), down=True)
    s = run_agent(session, tmp_path)
    assert not s["perfsonar_summary"]["ok"] and "Connection failed" in s["perfsonar_summary"]["error"]
    assert not s["perfsonar_pscheduler"]["ok"] and "Error connecting" in s["perfsonar_pscheduler"]["error"]
    assert len(session.calls) == 7          # https + http for summary and pScheduler API, https for both exporters and testpoint.json
    assert os.listdir(str(tmp_path)) == []


def test_external_address_follows_the_monitored_name():
    data = {"external_address": {"dns_name": "other.example.org", "mtu": 1500},
            "interfaces": [{"hostnames": {"192.0.2.10": ["ps.example.org"]}, "ipv4_address": ["192.0.2.10"],
                            "ipv6_address": ["2001:db8::10"], "mtu": 9000, "speed": 1, "iface": "eth1",
                            "counters": {}}]}
    ext = agent.fix_external_address("ps.example.org", data)["external_address"]
    assert ext["dns_name"] == "ps.example.org" and ext["mtu"] == 9000 and ext["ipv4_address"] == "192.0.2.10"


def section_ok(summary=SUMMARY, host="ps.example.org"):
    return {"host": host, "ok": True, "url": "http://x", "data": summary}


def test_summary_and_http_checks():
    assert checks.check_summary(section_ok())[0][0] == checks.OK
    assert checks.check_summary({"ok": False, "error": "Connection failed (x)"})[0][:2] == (checks.CRIT, "Connection failed (x)")
    assert checks.check_summary(None)[0][0] == checks.UNKNOWN
    assert checks.check_http(section_ok())[0][0] == checks.OK
    assert checks.check_http({"ok": False})[0][0] == checks.CRIT


def test_meshes_accepts_a_dns_name_of_the_host():
    other_name = dict(SUMMARY, templates=["https://psconfig.opensciencegrid.org/pub/auto/perfsonar.phy.bris.ac.uk"],
                      external_address=dict(SUMMARY["external_address"], dns_name="lcgplat.phy.bris.ac.uk"))
    section = section_ok(other_name, host="lcgplat.phy.bris.ac.uk")
    assert checks.check_meshes(section)[0][0] == checks.CRIT
    section["names"] = ["perfsonar.phy.bris.ac.uk"]
    assert checks.check_meshes(section)[0][:2] == (checks.OK, "Auto-URL configured correctly")


ALIAS_URL = "https://psconfig.opensciencegrid.org/pub/auto/perfsonar-1.example.org"
OWN_URL = "https://psconfig.opensciencegrid.org/pub/auto/ps.example.org"


def alias_section(auto_tasks=None):
    """Monitored as ps.example.org (a CNAME), subscribed under the CNAME's target perfsonar-1.example.org."""
    section = section_ok(dict(SUMMARY, templates=[ALIAS_URL]))
    section["names"] = ["perfsonar-1.example.org"]
    if auto_tasks is not None:
        section["auto_tasks"] = auto_tasks
    return section


def test_meshes_warns_when_the_alias_auto_url_is_empty():
    state, summary, details, _m = checks.check_meshes(alias_section({ALIAS_URL: 0, OWN_URL: 4}))[0]
    assert state == checks.WARN
    assert summary == "Auto-URL is for perfsonar-1.example.org, which has no tasks: the host runs no tests of its own"
    assert "The meshes list the host as ps.example.org, not perfsonar-1.example.org" in details
    assert "Use its own auto-URL instead: %s (4 tasks)" % OWN_URL in details
    # no tasks under either name: the host is in no mesh, not wrongly subscribed
    state, summary, details, _m = checks.check_meshes(alias_section({ALIAS_URL: 0, OWN_URL: 0}))[0]
    assert (state, summary) == (checks.OK, "Auto-URL configured correctly") and "in no mesh" in details
    assert checks.check_meshes(alias_section({ALIAS_URL: 0, OWN_URL: None}))[0][0] == checks.OK
    # tests under the alias, or no count (unreadable, or an older agent): as before
    state, summary, details, _m = checks.check_meshes(alias_section({ALIAS_URL: 7, OWN_URL: 0}))[0]
    assert (state, summary) == (checks.OK, "Auto-URL configured correctly")
    assert details.startswith("Subscribed as perfsonar-1.example.org (7 tasks)")
    assert checks.check_meshes(alias_section({ALIAS_URL: None}))[0][0] == checks.OK
    assert checks.check_meshes(alias_section())[0][0] == checks.OK
    # its own auto-URL next to the alias: fine
    both = alias_section({ALIAS_URL: 0})
    both["data"] = dict(both["data"], templates=[ALIAS_URL, OWN_URL])
    assert checks.check_meshes(both)[0][:2] == (checks.OK, "Auto-URL configured correctly")


def test_auto_url_helpers():
    assert checks.auto_url_name(ALIAS_URL) == "perfsonar-1.example.org"
    assert checks.auto_url_name("psconfig.opensciencegrid.org/pub/auto/PS.example.org/") == "ps.example.org"
    assert checks.auto_url_name("https://example.com/pub/auto/ps.example.org") is None
    assert checks.auto_url_name("https://psconfig.opensciencegrid.org/pub/config/wlcg") is None
    assert checks.auto_url_for(ALIAS_URL, "ps.example.org") == OWN_URL


def auto_pages(alias_tasks, own_tasks):
    summary = dict(SUMMARY, templates=[ALIAS_URL])
    p = pages(summary)
    p["/pub/auto/perfsonar-1.example.org"] = json.dumps({"tasks": {"t%d" % i: {} for i in range(alias_tasks)}})
    p["/pub/auto/ps.example.org"] = json.dumps({"tasks": {"t%d" % i: {} for i in range(own_tasks)}})
    return p, summary


def test_agent_counts_tasks_only_for_a_host_subscribed_under_another_name(tmp_path):
    p, _summary = auto_pages(0, 4)
    agent.dns_names = lambda h, a: ["perfsonar-1.example.org"]
    session = FakeSession(p)
    buf = io.StringIO()
    agent.target = lambda h: "192.0.2.10"
    agent.main(["ps.example.org", "--spool", str(tmp_path)], out=buf, session=session)
    s = sections(buf.getvalue())
    assert s["perfsonar_summary"]["auto_tasks"] == {ALIAS_URL: 0, OWN_URL: 4}
    assert checks.check_meshes(s["perfsonar_summary"])[0][0] == checks.WARN
    # subscribed under the monitored name: nothing fetched, nothing added
    calls = len(session.calls)
    plain = section_ok()
    assert agent.alias_auto_tasks("ps.example.org", plain, None, session) == {}
    assert len(session.calls) == calls
    # a name the pSConfig server does not know (404): no tasks
    assert agent.alias_auto_tasks("ps.example.org", alias_section(), None, FakeSession({})) == \
        {ALIAS_URL: 0, OWN_URL: 0}
    # unreadable auto-URL: no count
    assert agent.alias_auto_tasks("ps.example.org", alias_section(), None, FakeSession({}, down=True)) == \
        {ALIAS_URL: None, OWN_URL: None}


def test_a_slow_toolkit_is_not_unreachable():
    class Slow(FakeSession):
        def get(self, url, timeout=None, headers=None, verify=None):
            if "toolkit" in url:
                raise requests.exceptions.ReadTimeout("Read timed out")
            return FakeSession.get(self, url, timeout, headers, verify)
    s = agent.summary_section("ps.example.org", "192.0.2.10", 60, Slow(pages()))
    assert not s["ok"] and not s["unreachable"]
    d = agent.summary_section("ps.example.org", "192.0.2.10", 60, FakeSession(pages(), down=True))
    assert d["unreachable"]


def test_meshes_accepts_the_new_pwa_names_and_flags_missing_urls():
    assert checks.check_meshes(section_ok())[0][:2] == (checks.OK, "Auto-URL configured correctly")
    by_ip = dict(SUMMARY, templates=["https://192.41.236.40/pub/auto/ps.example.org"])
    assert checks.check_meshes(section_ok(by_ip))[0][0] == checks.OK
    other = dict(SUMMARY, templates=["https://example.com/pub/auto/ps.example.org"])
    assert checks.check_meshes(section_ok(other))[0][:2] == (checks.CRIT, "Auto-mesh URL is missing/incorrect")
    assert checks.check_meshes(section_ok(dict(SUMMARY, templates=[])))[0][1] == "No meshes configured"
    assert checks.check_meshes({"ok": False})[0][0] == checks.UNKNOWN


def test_hardware_check_flags_small_memory_but_not_vms():
    state, summary, details, metrics = checks.check_hardware(section_ok())[0]
    assert state == checks.OK and summary == "CPU:2/8cores/2400Mhz RAM:16GB NIC:10.0Gbps/9000MTU/IPv6 enabled"
    assert metrics == [("mem_total_gb", 16)]
    assert checks.check_hardware(section_ok(dict(SUMMARY, host_memory=2)))[0][0] == checks.CRIT
    assert checks.check_hardware(section_ok(dict(SUMMARY, host_memory=2, is_vm=1)))[0][0] == checks.OK


def test_pscheduler_metrics_keep_the_names_the_analytics_use():
    state, summary, details, metrics = checks.check_pscheduler(
        {"ok": True, "stats": {"pending": 3, "finished": 10, "archiver_backlog": 0}})[0]
    assert state == checks.OK and metrics == [("pscheduler_pending", 3), ("pscheduler_finished", 10),
                                              ("pscheduler_archiver_backlog", 0)]
    assert checks.check_pscheduler({"ok": False, "error": "Error connecting"})[0][0] == checks.CRIT
