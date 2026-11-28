"""OSG testpoints (/osg/testpoint.json), exporters restricted by the site (403), and the IPv6 fallback."""
import importlib
import json
import os
import socket
import sys

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from cmk_addons.plugins.perfsonar.lib import agent, checks  # noqa: E402
from test_perfsonar_plugin import FakeResponse, FakeSession, pages, run_agent  # noqa: E402

TESTPOINT = {
    "schema": "osg-testpoint/1", "generated": "2026-11-28T20:41:02Z", "fqdn": "ps.example.org",
    "perfsonar": {"version": "5.2.6", "bundle": "perfsonar-testpoint"},
    "osg": {"build": "123", "features": ["metadata"], "tls": {"source": "letsencrypt", "name": "ps.example.org"}},
    "host": {"image": {"digest": "sha256:" + "a" * 64}, "chrony": {"reference": "PHC0", "synchronized": True}},
    "summary": {
        "toolkit_name": "perfsonar-testpoint", "toolkit_version": "5.2.6",
        "external_address": {"dns_name": "other.example.org", "iface": "eth1", "ipv4_address": "192.0.2.11"},
        "interfaces": [
            {"iface": "eth0", "mtu": 9000, "speed": 10000000000, "ipv4_address": ["192.0.2.10"],
             "ipv6_address": ["2001:db8::10"], "hostnames": {"192.0.2.10": ["ps.example.org"]}},
            {"iface": "eth1", "mtu": 1500, "ipv4_address": ["192.0.2.11"], "ipv6_address": [],
             "hostnames": {"192.0.2.11": ["other.example.org"]}}],
        "ntp": {"synchronized": 1}, "config": {"site_name": "EXAMPLE"},
        "administrator": {"name": "Admins", "email": "admins@example.org"},
        "templates": ["https://psconfig.aglt2.org/pub/auto/ps.example.org"],
        "cpu_cores": "16", "cpus": "1", "host_memory": 31,
    },
}


class RestrictedSession(FakeSession):
    """Like FakeSession, but answers 403 for paths starting with one of `forbidden`."""

    def __init__(self, pages, forbidden=()):
        FakeSession.__init__(self, pages)
        self.forbidden = forbidden

    def get(self, url, timeout=None, headers=None, verify=None):
        path = "/" + url.split("/", 3)[3]
        if any(path.startswith(f) for f in self.forbidden):
            self.calls.append((url, headers.get("Host"), verify))
            return FakeResponse(403, "Forbidden")
        return FakeSession.get(self, url, timeout, headers, verify)


def test_a_testpoint_is_described_by_testpoint_json_without_the_toolkit_summary(tmp_path):
    p = pages()
    p[agent.TESTPOINT_PATH] = json.dumps(TESTPOINT)
    session = FakeSession(p)
    s = run_agent(session, tmp_path)
    summary = s["perfsonar_summary"]
    assert summary["ok"] and summary["source"] == "osg-testpoint" and summary["url"].endswith(agent.TESTPOINT_PATH)
    assert not any(agent.SUMMARY_PATH in u for u, _h, _v in session.calls)        # the slow call is skipped
    # external_address points at the NIC of the monitored name, as for toolkit summaries
    assert summary["data"]["external_address"]["dns_name"] == "ps.example.org"
    assert summary["data"]["external_address"]["ipv4_address"] == "192.0.2.10"
    assert "summary" not in s["perfsonar_testpoint"]["doc"] and s["perfsonar_testpoint"]["doc"]["osg"]["build"] == "123"
    spooled = json.load(open(str(tmp_path / "ps.example.org.json")))           # feeds the analytics meta document
    assert spooled["data"]["config"]["site_name"] == "EXAMPLE" and spooled["data"]["ntp"]["synchronized"] == 1
    assert checks.check_summary(summary)[0][:2] == (checks.OK, "OSG testpoint metadata retrieved (/osg/testpoint.json)")


def test_an_unknown_testpoint_schema_falls_back_to_the_toolkit_summary(tmp_path):
    p = pages()
    p[agent.TESTPOINT_PATH] = json.dumps(dict(TESTPOINT, schema="osg-testpoint/99"))
    session = FakeSession(p)
    s = run_agent(session, tmp_path)
    assert s["perfsonar_summary"]["ok"] and "source" not in s["perfsonar_summary"]
    assert any(agent.SUMMARY_PATH in u for u, _h, _v in session.calls)
    assert "perfsonar_testpoint" not in s


def test_hosts_without_testpoint_json_have_no_testpoint_section(tmp_path):
    s = run_agent(FakeSession(pages()), tmp_path)
    assert "perfsonar_testpoint" not in s and s["perfsonar_summary"]["ok"]


def test_exporters_answering_403_are_reported_as_restricted(tmp_path):
    session = RestrictedSession(pages(), forbidden=("/node_exporter", "/perfsonar_host_exporter"))
    s = run_agent(session, tmp_path)
    node, exporter = s["perfsonar_node"], s["perfsonar_exporter"]
    assert node["restricted"] and exporter["restricted"] and checks.is_restricted(node)
    state, text, details, _m = checks.check_units(node)[0]
    assert state == checks.WARN and "restricted" in text and "192.41.236.109" in details
    assert checks.check_psconfig_agent(exporter, 0)[0][0] == checks.WARN
    # one finding per exporter: the other node_exporter checks stay "not available"
    assert checks.check_filesystems(node)[0][0] == checks.UNKNOWN
    assert checks.check_lookup_registration(exporter)[0][0] == checks.UNKNOWN


def test_a_missing_exporter_is_not_restricted(tmp_path):
    s = run_agent(FakeSession(pages()), tmp_path)                              # 404 for both exporters
    assert not s["perfsonar_node"]["restricted"] and not checks.is_restricted(s["perfsonar_node"])
    assert checks.check_units(s["perfsonar_node"])[0][0] == checks.UNKNOWN


def test_http_status_reads_requests_errors():
    r = requests.models.Response()
    r.status_code = 403
    assert agent.http_status(requests.exceptions.HTTPError("403 Client Error", response=r)) == 403
    assert agent.http_status(requests.exceptions.HTTPError("HTTP 503")) == 503
    assert agent.http_status(requests.exceptions.ConnectionError("refused 403 times")) is None


def test_target_falls_back_to_ipv6_when_ipv4_does_not_connect(monkeypatch):
    # run_agent() replaces agent.target for the other tests; reload for the real one
    fresh = importlib.reload(agent)
    addrs = {socket.AF_INET: ["192.0.2.10"], socket.AF_INET6: ["2001:db8::10"]}
    monkeypatch.setattr(fresh, "addresses", lambda host, family: addrs[family])
    assert fresh.target("ps.example.org", connect=lambda a: True) == "192.0.2.10"
    assert fresh.target("ps.example.org", connect=lambda a: ":" in a) == "2001:db8::10"
    assert fresh.target("ps.example.org", connect=lambda a: False) == "192.0.2.10"   # neither: keep IPv4
    addrs[socket.AF_INET] = []
    assert fresh.target("ps.example.org", connect=lambda a: False) == "ps.example.org"
    assert fresh.target("ps.example.org", connect=lambda a: True) == "2001:db8::10"
    addrs[socket.AF_INET], addrs[socket.AF_INET6] = ["192.0.2.10"], []
    assert fresh.target("ps.example.org", connect=lambda a: False) == "192.0.2.10"   # IPv4 only: no probe needed
