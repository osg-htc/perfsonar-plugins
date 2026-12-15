"""CheckMK special agent for one perfSONAR host (psetf phase 2).

Fetches, once per run:
  - the toolkit summary  /toolkit/services/host.cgi?method=get_summary
  - the pScheduler run statistics  /pscheduler/stat/runs/<state>, /pscheduler/stat/archiving/backlog
and prints them as two agent sections of one JSON line each:

  <<<perfsonar_summary:sep(0)>>>     {"host": ..., "ok": true, "url": ..., "data": {...}}  or  {"ok": false, "error": ...}
  <<<perfsonar_pscheduler:sep(0)>>>  {"host": ..., "ok": true, "stats": {"pending": 3, ...}}  or  {"ok": false, ...}

Requests go to the host's IPv4 address with the host name as Host header (the name itself
when the host has no IPv4 address), without certificate verification, as check_ps did. Unlike
check_ps they try HTTPS first (perfSONAR 5 serves the toolkit and pScheduler there; port 80 is
often filtered), reuse the scheme that answered, fetch the pScheduler statistics in parallel and
stop at an overall deadline, so one run fits CheckMK's 60 s service check timeout.

With --spool DIR the (fixed-up) summary is also written to DIR/<host>.json for the exporter
that sends the analytics "meta" documents.

OSG testpoints (container image with the "metadata" feature) serve /osg/testpoint.json
(schema osg-testpoint/1), a static file whose "summary" block has the toolkit summary's
fields with correct values. When it answers, it is used as the summary and the slow, partly
wrong toolkit summary is not fetched; the rest of the file goes to <<<perfsonar_testpoint>>>.

Address: the first IPv4 address when its HTTPS port accepts a connection, else the first IPv6
address that does (hosts whose IPv4 path is filtered), else the IPv4 address (or the name).

Exporters that answer 403 are restricted by the site's allow-list; their sections say so
("restricted": true) so the checks can report that instead of "not available".
"""
import argparse
import concurrent.futures
import json
import os
import re
import socket
import ssl
import sys
import time

import requests
from requests.adapters import HTTPAdapter

from . import checks

try:  # urllib3 >= 1.26 / 2.x
    from urllib3.exceptions import InsecureRequestWarning
    requests.packages.urllib3.disable_warnings(InsecureRequestWarning)
except Exception:  # pragma: no cover
    pass

SUMMARY_PATH = "/toolkit/services/host.cgi?method=get_summary"
TESTPOINT_PATH = "/osg/testpoint.json"       # OSG testpoint image, HTTPS only, static file
TESTPOINT_SCHEMA = "osg-testpoint/1"
TESTPOINT_TIMEOUT = 10
PROBE_TIMEOUT = 5    # seconds for the TCP connect that picks the address family
EXPORTER_PATH = "/perfsonar_host_exporter/"   # perfsonar-host-metrics, perfSONAR 5.1+, HTTPS only
# The exporter runs `pscheduler metrics` on the host for each request; where that hangs it answers 504
# only after 60 s (QMUL, TRIUMF, Nov 2026) while the pScheduler API answers in < 1 s. A healthy exporter
# answers in about 1 s, so give it 15 s and leave the rest of the deadline to the API fallback.
EXPORTER_TIMEOUT = 15
AUTO_TIMEOUT = 10     # seconds for one pSConfig auto-URL (only for hosts subscribed under another name)
# node_exporter (package prometheus-node-exporter), proxied by the toolkit's Apache. Only the
# collectors psetf uses: about 54 KB instead of 136 KB per host.
NODE_PATH = ("/node_exporter/metrics?collect[]=systemd&collect[]=timex&collect[]=filesystem&collect[]=meminfo"
             "&collect[]=cpu&collect[]=dmi&collect[]=os&collect[]=netclass")
PERFSONAR_UNITS = re.compile(r"pscheduler|owamp|twamp|psconfig|perfsonar|lsregistration|lscache|httpd|apache2|"
                             r"opensearch|logstash|grafana|chronyd|ntpd")
REAL_FILESYSTEMS = ("ext2", "ext3", "ext4", "xfs", "btrfs", "zfs")
CONNECT_TIMEOUT = 15  # seconds to connect, TLS handshake included (urllib3 applies it to both); some toolkits take 5-7 s.
                      # Dead hosts must not hold up CheckMK's discovery batches (108 s per batch).
PSCHEDULER_STATES = ("pending", "running", "overdue", "missed", "failed", "nonstart", "finished")


def addresses(host, family):
    try:
        return [ai[4][0] for ai in socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)]
    except (socket.gaierror, UnicodeError):
        return []


def can_connect(address, port=443, timeout=PROBE_TIMEOUT):
    try:
        socket.create_connection((address, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def target(host, connect=can_connect):
    """The address to connect to: the first IPv4 address if port 443 answers there, else the first
    IPv6 address where it does, else the IPv4 address (or the name when there is none)."""
    v4, v6 = addresses(host, socket.AF_INET), addresses(host, socket.AF_INET6)
    if v4 and (connect(v4[0]) or not v6):
        return v4[0]
    for a in v6[:2]:
        if connect(a):
            return a
    return v4[0] if v4 else host


def http_status(error):
    """The HTTP status of a failed request (requests' HTTPError), else None."""
    response = getattr(error, "response", None)
    if response is not None and getattr(response, "status_code", None):
        return response.status_code
    m = re.search(r"\b([45]\d\d)\b", str(error))
    return int(m.group(1)) if m and isinstance(error, requests.exceptions.HTTPError) else None


def restricted(fetch_error):
    """Every scheme answered 403: the site's allow-list does not include psetf."""
    return bool(fetch_error.errors) and all(http_status(e) == 403 for _s, e in fetch_error.errors)


DEADLINE = 45  # seconds for the whole run: CheckMK kills the "Check_MK" service after 60 s


# TLS key exchange: classic groups only. OpenSSL 3.5 (CheckMK 2.5's) offers a post-quantum hybrid
# key share by default; its large ClientHello made some toolkits' handshakes hang (e.g. lpnhe-psl.in2p3.fr:
# 30 s timeout by default, 5 s with P-256). P-256 is mandatory for every TLS 1.3 server.
TLS_GROUPS = "X25519:prime256v1:secp384r1"


def classic_tls_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if hasattr(ctx, "set_groups"):          # Python 3.15+
        ctx.set_groups(TLS_GROUPS)
    else:
        ctx.set_ecdh_curve("prime256v1")    # a single classic group; enough for TLS 1.2 and 1.3
    return ctx


class ClassicTLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = classic_tls_context()
        return HTTPAdapter.init_poolmanager(self, *args, **kwargs)


def make_session():
    session = requests.Session()
    session.mount("https://", ClassicTLSAdapter(pool_maxsize=10))
    return session


class Budget(object):
    """Time left until the run's deadline."""

    def __init__(self, seconds):
        self.end = time.time() + seconds

    def left(self):
        return max(0.0, self.end - time.time())


class FetchError(requests.exceptions.RequestException):
    """Every scheme failed. `unreachable`: all failures were failed connections (not slow answers)."""

    def __init__(self, errors):
        self.errors = errors
        self.unreachable = bool(errors) and all(
            isinstance(e, requests.exceptions.ConnectionError) and not isinstance(e, requests.exceptions.ReadTimeout)
            for _s, e in errors)
        requests.exceptions.RequestException.__init__(self, "; ".join("%s: %s" % (s, e) for s, e in errors))


def get(host, address, path, timeout, session=requests, schemes=("https", "http"), budget=None):
    """GET path, trying `schemes` in order; returns (response text, url, scheme) or raises FetchError."""
    errors = []
    hostport = "[%s]" % address if ":" in address else address
    for scheme in schemes:
        left = budget.left() if budget else timeout
        if left < 1:
            errors.append((scheme, requests.exceptions.Timeout("no time left before the deadline")))
            break
        url = "%s://%s%s" % (scheme, hostport, path)
        try:
            r = session.get(url, timeout=(min(CONNECT_TIMEOUT, left), min(timeout, left)),
                            headers={"Host": host}, verify=False)
            r.raise_for_status()
            return r.text, url, scheme
        except requests.exceptions.RequestException as e:
            errors.append((scheme, e))
    raise FetchError(errors)


def fix_external_address(host, data):
    """The toolkit may report another name as its external address (multi-homed hosts);
    point external_address at the interface that carries the monitored name, as check_ps did."""
    ext = data.get("external_address")
    if not isinstance(ext, dict) or (ext.get("dns_name") or "").strip().lower() == host:
        return data
    ext["dns_name"] = host
    for iface in data.get("interfaces") or []:
        for _ip, names in (iface.get("hostnames") or {}).items():
            if host in (names or []):
                for key in ("counters", "mtu", "speed", "iface"):
                    if key in iface:
                        ext[key] = iface[key]
                if iface.get("ipv4_address"):
                    ext["address"] = iface["ipv4_address"]
                    ext["ipv4_address"] = iface["ipv4_address"][0]
                if iface.get("ipv6_address"):
                    ext["ipv6_address"] = iface["ipv6_address"][0]
    return data


def summary_section(host, address, timeout, session=requests, budget=None):
    try:
        text, url, scheme = get(host, address, SUMMARY_PATH, timeout, session, budget=budget)
    except FetchError as e:
        # only failed connections (refused, no route, connect timeout) mean the host is unreachable;
        # a slow answer (read timeout) does not, and the pScheduler API may still answer
        return {"host": host, "ok": False, "error": "Connection failed (%s)" % e, "unreachable": e.unreachable}
    try:
        data = json.loads(text)
    except ValueError:
        return {"host": host, "ok": False, "url": url, "error": "Unable to parse toolkit metadata"}
    return {"host": host, "ok": True, "url": url, "scheme": scheme, "data": fix_external_address(host, data)}


_SAMPLE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')


def parse_prometheus(text, prefix="perfsonar_"):
    """Prometheus text format -> [[name, {label: value}, number]] for the metrics starting with prefix."""
    out = []
    for line in text.splitlines():
        if not line or line.startswith("#") or not line.startswith(prefix):
            continue
        m = _SAMPLE.match(line)
        if not m:
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            continue
        labels = {k: v.replace('\\"', '"') for k, v in _LABEL.findall(m.group(2) or "")}
        out.append([m.group(1), labels, value])
    return out


def testpoint_section(host, address, session=requests, budget=None):
    """/osg/testpoint.json of an OSG testpoint, or {"ok": False} (most hosts: 404)."""
    try:
        text, url, scheme = get(host, address, TESTPOINT_PATH, TESTPOINT_TIMEOUT, session, ("https",), budget)
    except FetchError as e:
        return {"host": host, "ok": False, "error": str(e), "restricted": restricted(e)}
    try:
        doc = json.loads(text)
    except ValueError:
        return {"host": host, "ok": False, "url": url, "error": "testpoint.json is not JSON"}
    if not isinstance(doc, dict) or doc.get("schema") != TESTPOINT_SCHEMA or not isinstance(doc.get("summary"), dict):
        return {"host": host, "ok": False, "url": url, "error": "testpoint.json: unknown schema %r" %
                (doc.get("schema") if isinstance(doc, dict) else None)}
    return {"host": host, "ok": True, "url": url, "scheme": scheme, "doc": doc}


def summary_from_testpoint(host, testpoint):
    """The summary section built from testpoint.json's toolkit-shaped "summary" block."""
    data = dict(testpoint["doc"]["summary"])
    return {"host": host, "ok": True, "url": testpoint["url"], "scheme": testpoint["scheme"],
            "source": "osg-testpoint", "data": fix_external_address(host, data)}


def exporter_section(host, address, timeout, session=requests, budget=None):
    """The perfSONAR host exporter's perfsonar_* metrics (pScheduler, pSConfig, bundle, Lookup Service)."""
    try:
        text, url, _scheme = get(host, address, EXPORTER_PATH, min(timeout, EXPORTER_TIMEOUT), session,
                                 ("https",), budget)
    except FetchError as e:
        return {"host": host, "ok": False, "error": str(e), "restricted": restricted(e)}
    samples = parse_prometheus(text)
    if not samples:
        return {"host": host, "ok": False, "url": url, "error": "no perfsonar_* metrics in the answer"}
    return {"host": host, "ok": True, "url": url, "samples": samples}


def node_section(host, address, timeout, session=requests, budget=None):
    """node_exporter, reduced to what the checks use (the raw page is far too big for a section)."""
    try:
        text, url, _scheme = get(host, address, NODE_PATH, min(timeout, EXPORTER_TIMEOUT), session, ("https",), budget)
    except FetchError as e:
        return {"host": host, "ok": False, "error": str(e), "restricted": restricted(e)}
    samples = parse_prometheus(text, prefix="node_")
    if not samples:
        return {"host": host, "ok": False, "url": url, "error": "no node_* metrics in the answer"}
    out = {"host": host, "ok": True, "url": url, "units": {}, "filesystems": {}, "nics": {}, "cpus": 0}
    cpus = set()
    for name, labels, value in samples:
        if name == "node_systemd_unit_state":
            unit = labels.get("name", "")
            if value == 1 and PERFSONAR_UNITS.search(unit):
                out["units"][unit] = labels.get("state")
        elif name in ("node_filesystem_avail_bytes", "node_filesystem_size_bytes"):
            if labels.get("fstype") in REAL_FILESYSTEMS:
                fs = out["filesystems"].setdefault(labels.get("mountpoint", "?"),
                                                   {"fstype": labels.get("fstype"), "device": labels.get("device")})
                fs["avail" if name.endswith("avail_bytes") else "size"] = value
        elif name == "node_cpu_seconds_total":
            cpus.add(labels.get("cpu"))
        elif name == "node_memory_MemTotal_bytes":
            out["mem_bytes"] = value
        elif name == "node_timex_sync_status":
            out["clock_synchronized"] = value
        elif name == "node_timex_offset_seconds":
            out["clock_offset"] = value
        elif name == "node_dmi_info":
            out["dmi"] = {k: labels.get(k) for k in ("sys_vendor", "product_name", "system_vendor") if labels.get(k)}
        elif name == "node_os_info":
            out["os"] = labels.get("pretty_name") or labels.get("name")
        elif name in ("node_network_speed_bytes", "node_network_mtu_bytes") and labels.get("device") != "lo":
            nic = out["nics"].setdefault(labels.get("device", "?"), {})
            nic["speed_bytes" if name.endswith("speed_bytes") else "mtu"] = value
    out["cpus"] = len(cpus - {None})
    return out


# exporter metric -> the pScheduler statistics' names (those of /pscheduler/stat and the analytics documents)
_RUNS = {"pending": "pending", "running": "running", "overdue": "overdue", "missed": "missed", "failed": "failed",
         "nonstart": "nonstart", "finished": "finished", "on-deck": "on_deck", "cleanup": "cleanup",
         "preempted": "preempted"}


def pscheduler_from_exporter(host, exporter):
    """The pScheduler statistics from the exporter, or None when it has none."""
    stats = {}
    for name, labels, value in exporter.get("samples") or []:
        state = labels.get("state")
        if name == "perfsonar_pscheduler_runs" and state in _RUNS:
            stats[_RUNS[state]] = int(value)
        elif name == "perfsonar_pscheduler_archiving" and state in ("backlog", "upcoming"):
            stats["archiver_backlog" if state == "backlog" else "archiving_upcoming"] = int(value)
        elif name == "perfsonar_pscheduler_http_queue" and state in ("backlog", "length"):
            stats["http_queue_" + state] = int(value)
        elif name == "perfsonar_pscheduler_paused":
            stats["paused"] = int(value)
    if "pending" not in stats:
        return None
    return {"host": host, "ok": True, "stats": stats, "source": "exporter"}


def pscheduler_section(host, address, timeout, session=requests, unreachable=False, budget=None, scheme=None):
    if unreachable:   # neither HTTPS nor HTTP answered for the summary: don't wait on the same ports again
        return {"host": host, "ok": False, "error": "Error connecting to pscheduler API (host unreachable)"}
    schemes = (scheme,) + tuple(s for s in ("https", "http") if s != scheme) if scheme else ("https", "http")
    # the first request decides whether the API answers at all, and over which scheme
    try:
        text, _url, scheme = get(host, address, "/pscheduler/stat/runs/pending", timeout, session, schemes, budget)
        stats = {"pending": int(text.strip())}
    except requests.exceptions.RequestException as e:
        return {"host": host, "ok": False, "error": "Error connecting to pscheduler API (%s)" % e}
    except ValueError:
        return {"host": host, "ok": False, "error": "Unexpected answer from the pscheduler API"}
    paths = [("/pscheduler/stat/runs/" + s, s) for s in PSCHEDULER_STATES if s != "pending"]
    paths.append(("/pscheduler/stat/archiving/backlog", "archiver_backlog"))

    def one(item):
        path, name = item
        try:
            text, _url, _s = get(host, address, path, timeout, session, (scheme,), budget)
            return name, int(text.strip())
        except (requests.exceptions.RequestException, ValueError):
            return name, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(paths)) as pool:
        for name, value in pool.map(one, paths):
            if value is not None:
                stats[name] = value
    return {"host": host, "ok": True, "stats": stats}


def dns_names(host, address):
    """The names DNS gives the host: canonical name and reverse lookup of its address.
    Hosts may subscribe to their pSConfig auto-URL under one of these (check_ps used getfqdn)."""
    names = set()
    try:
        names.add(socket.getfqdn(host).lower())
    except (OSError, UnicodeError):
        pass
    try:
        names.add(socket.gethostbyaddr(address)[0].lower())
    except (OSError, UnicodeError):
        pass
    return sorted(n for n in names if n and n != host)


def auto_task_count(url, session=requests, budget=None):
    """How many tasks a pSConfig auto-URL holds (0 when the server does not know the name: 404),
    or None when it cannot be read."""
    left = min(AUTO_TIMEOUT, budget.left()) if budget else AUTO_TIMEOUT
    if left < 1:
        return None
    try:
        r = session.get(url, timeout=(min(CONNECT_TIMEOUT, left), left), headers={}, verify=False)
        if r.status_code == 404:
            return 0
        r.raise_for_status()
        return len(json.loads(r.text).get("tasks") or {})
    except (requests.exceptions.RequestException, ValueError, AttributeError):
        return None


def alias_auto_tasks(host, summary, exporter, session=requests, budget=None):
    """Task counts of the auto-URLs a host subscribes to under another of its DNS names, and of its own
    auto-URL on the same server. Empty (and nothing fetched) when it subscribes under its monitored
    name, as nearly every host does. A host listed in the meshes by one name whose agent asks under
    another (a CNAME's target, its reverse name) gets an empty configuration and tests nothing itself."""
    configured = checks.configured_meshes(summary, exporter)
    if not isinstance(configured, list):
        return {}
    names = checks.host_names(summary)
    found = [(url, checks.auto_url_name(url)) for url in configured]
    if any(name == host for _url, name in found):
        return {}
    urls = []
    for url, name in found:
        if name and name != host and name in names:
            urls += [url, checks.auto_url_for(url, host)]
    return {url: auto_task_count(url, session, budget) for url in dict.fromkeys(urls)}


def spool(directory, host, section):
    if not (directory and section.get("ok")):
        return
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".%s.json.tmp" % host)
    with open(tmp, "w") as f:
        json.dump({"timestamp": time.time(), "host": host, "data": section["data"]}, f)
    os.rename(tmp, os.path.join(directory, host + ".json"))


def main(argv=None, out=sys.stdout, session=None):
    ap = argparse.ArgumentParser(description="CheckMK special agent for a perfSONAR host")
    ap.add_argument("host")
    ap.add_argument("--timeout", type=float, default=60, help="read timeout per HTTP request (check_ps used 60)")
    ap.add_argument("--deadline", type=float, default=DEADLINE, help="seconds for the whole run")
    default_spool = os.path.join(os.environ["OMD_ROOT"], "var", "psetf", "summaries") if os.environ.get("OMD_ROOT") else None
    ap.add_argument("--spool", default=default_spool,
                    help="directory to write <host>.json toolkit summaries to (default: $OMD_ROOT/var/psetf/summaries)")
    args = ap.parse_args(argv)
    host = args.host.strip().lower()
    session = session or make_session()
    address = target(host)
    budget = Budget(args.deadline)
    # summary and exporter in parallel; the pScheduler statistics come from the exporter when it has
    # them, else from /pscheduler/stat, started as soon as the exporter has answered (not after a
    # slow summary, which must not use up the pScheduler's time)
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        node_job = pool.submit(node_section, host, address, args.timeout, session, budget)
        exporter_job = pool.submit(exporter_section, host, address, args.timeout, session, budget)
        # an OSG testpoint's static testpoint.json replaces the slow toolkit summary
        testpoint = pool.submit(testpoint_section, host, address, session, budget).result()
        summary_job = None if testpoint.get("ok") else \
            pool.submit(summary_section, host, address, args.timeout, session, budget)
        exporter = exporter_job.result()
        pscheduler = pscheduler_from_exporter(host, exporter) if exporter.get("ok") else None
        pscheduler_job = None if pscheduler else \
            pool.submit(pscheduler_section, host, address, args.timeout, session, budget=budget)
        summary = summary_from_testpoint(host, testpoint) if testpoint.get("ok") else summary_job.result()
        pscheduler = pscheduler or pscheduler_job.result()
        node = node_job.result()
    summary["names"] = dns_names(host, address)
    summary["address"] = address
    auto_tasks = alias_auto_tasks(host, summary, exporter, session, budget)
    if auto_tasks:
        summary["auto_tasks"] = auto_tasks
    out.write("<<<perfsonar_summary:sep(0)>>>\n%s\n" % json.dumps(summary, sort_keys=True))
    out.write("<<<perfsonar_pscheduler:sep(0)>>>\n%s\n" % json.dumps(pscheduler, sort_keys=True))
    out.write("<<<perfsonar_exporter:sep(0)>>>\n%s\n" % json.dumps(exporter, sort_keys=True))
    out.write("<<<perfsonar_node:sep(0)>>>\n%s\n" % json.dumps(node, sort_keys=True))
    if testpoint.get("ok"):
        doc = {k: v for k, v in testpoint["doc"].items() if k != "summary"}
        out.write("<<<perfsonar_testpoint:sep(0)>>>\n%s\n" % json.dumps(
            {"host": host, "ok": True, "url": testpoint["url"], "doc": doc}, sort_keys=True))
    try:
        spool(args.spool, host, summary)
    except OSError as e:
        sys.stderr.write("unable to spool the summary: %s\n" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
