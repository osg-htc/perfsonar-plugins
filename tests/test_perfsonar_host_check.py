"""Tests for the host check (libexec/check_perfsonar_host): 443 over IPv4, or else IPv6.

A fake check_tcp stands in for the Nagios plugin; it succeeds for the families listed in FAKE_OK.
"""
import ast
import os
import stat
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "cmk_addons", "plugins", "perfsonar", "libexec", "check_perfsonar_host")

FAKE_CHECK_TCP = """#!/bin/bash
fam=""; host=""
while [ $# -gt 0 ]; do
    case $1 in -4) fam=4 ;; -6) fam=6 ;; -H) host=$2; shift ;; esac
    shift
done
echo "$fam $host" >> "$FAKE_LOG"
case " $FAKE_OK " in
    *" $fam "*) echo "TCP OK - 0.010 second response time on $host port 443|time=0.010000s;;;0.000000;10.000000"; exit 0 ;;
esac
echo "CRITICAL - Socket timeout after 10 seconds"
exit 2
"""


@pytest.fixture
def plugins(tmp_path):
    path = tmp_path / "check_tcp"
    path.write_text(FAKE_CHECK_TCP)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return tmp_path


def run(plugins, v4, v6, ok):
    log = plugins / "calls"
    env = dict(os.environ, FAKE_OK=ok, FAKE_LOG=str(log))
    p = subprocess.run(["bash", SCRIPT, str(plugins), v4, v6], capture_output=True, text=True, env=env)
    calls = log.read_text().split("\n")[:-1] if log.exists() else []
    return p.returncode, p.stdout.strip(), calls


def test_ipv4_answers_and_ipv6_is_not_tried(plugins):
    code, out, calls = run(plugins, "192.0.2.1", "2001:db8::1", "4 6")
    assert code == 0
    assert out.startswith("IPv4 TCP OK") and "|time=" in out
    assert calls == ["4 192.0.2.1"]


def test_ipv6_only_answering_host_is_up_and_says_why(plugins):
    code, out, calls = run(plugins, "192.0.2.1", "2001:db8::1", "6")
    assert code == 0
    status, perf = out.split("|")
    assert status.startswith("IPv6 TCP OK") and "(IPv4 failed: CRITICAL - Socket timeout" in status
    assert perf.startswith("time=0.010000s")
    assert calls == ["4 192.0.2.1", "6 2001:db8::1"]


def test_host_without_ipv6_is_down_when_ipv4_fails(plugins):
    code, out, calls = run(plugins, "192.0.2.1", "", "")
    assert code == 2
    assert out == "CRITICAL - port 443 unreachable. IPv4: CRITICAL - Socket timeout after 10 seconds"
    assert calls == ["4 192.0.2.1"]


def test_ipv6_only_host(plugins):
    assert run(plugins, "", "2001:db8::1", "6")[0] == 0
    code, out, calls = run(plugins, "", "2001:db8::1", "")
    assert code == 2 and out.startswith("CRITICAL - port 443 unreachable. IPv6: ")
    assert calls[-1] == "6 2001:db8::1"


def test_both_fail_reports_both(plugins):
    code, out, _calls = run(plugins, "192.0.2.1", "2001:db8::1", "")
    assert code == 2
    assert "IPv4: CRITICAL" in out and "; IPv6: CRITICAL" in out


def test_no_address_is_unknown(plugins):
    code, out, calls = run(plugins, "", "", "4 6")
    assert code == 3 and calls == []


def test_the_rule_runs_this_script_with_both_addresses():
    from psetf import site_setup
    rule = [r for r in site_setup.RULES if r[0] == "host_check_commands"]
    assert len(rule) == 1
    kind, command = ast.literal_eval(rule[0][2])
    assert kind == "custom"
    assert command.split()[0].endswith("/cmk_addons/plugins/perfsonar/libexec/check_perfsonar_host")
    assert command.split()[1:] == ["$USER1$", "'$_HOSTADDRESS_4$'", "'$_HOSTADDRESS_6$'"]
    assert os.access(SCRIPT, os.X_OK)
