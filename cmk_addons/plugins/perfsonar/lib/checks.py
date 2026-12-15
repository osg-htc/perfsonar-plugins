"""Check logic for the perfSONAR special agent's sections, without CheckMK imports (testable anywhere).

Ported from check_ps (toolkit summary, http/https, meshes, hardware) and check_ps_psched
(pScheduler statistics) of the retired ETF psetf (tag 1.4.6 has them). Every function returns a list of
(state, summary, details, metrics) where state is 0 OK, 1 WARN, 2 CRIT, 3 UNKNOWN and
metrics is a list of (name, value).
"""
import ipaddress
import json
from urllib.parse import urlsplit


OK, WARN, CRIT, UNKNOWN = 0, 1, 2, 3

DOCS = "Documentation: https://osg-htc.org/networking/perfsonar/faq/"
CONFIG_HOSTS = ("psconfig.opensciencegrid.org", "psconfig-itb.opensciencegrid.org", "psconfig.aglt2.org",
                "psconfig-itb.aglt2.org", "psconfig.osg-htc.org", "meshconfig.opensciencegrid.org",
                "meshconfig.grid.iu.edu")
TARGET_MEMORY_GB = 4
RESTRICTED_ADVICE = ("The site's exporter allow-list does not include psetf. Allow psetf.aglt2.org "
                     "(192.41.236.109 and 2001:48a8:68f7:8001:192:41:236:109): on OSG testpoints in "
                     "/opt/perfsonar-tp/conf/exporter-allow.conf, on toolkits with "
                     "perfSONAR-configure-exporter-acls.sh.\n" + DOCS)
PSCHEDULER_METRICS = ("pending", "running", "overdue", "missed", "failed", "nonstart", "finished",
                      "archiver_backlog",
                      # only from the perfSONAR host exporter
                      "on_deck", "cleanup", "preempted", "archiving_upcoming", "http_queue_backlog",
                      "http_queue_length", "paused")


def count(n, noun):
    """'1 filesystem', '2 filesystems'."""
    return "%d %s%s" % (n, noun, "" if n == 1 else "s")


def parse(string_table):
    """A sep(0) section of one JSON line -> dict (None when empty or unreadable)."""
    try:
        return json.loads(string_table[0][0])
    except (IndexError, ValueError, TypeError):
        return None


def _data(section):
    return (section or {}).get("data") if (section or {}).get("ok") else None


def is_restricted(section):
    """The exporter answered 403 (site allow-list) rather than being absent or broken."""
    return bool(section) and not section.get("ok") and bool(section.get("restricted"))


def _restricted_result(what):
    return [(WARN, "%s restricted by the site (HTTP 403): psetf is not on its allow-list" % what,
             RESTRICTED_ADVICE, [])]


# ---------------------------------------------------------------- the perfSONAR host exporter (5.1+)
def exporter_view(section):
    """The exporter section in a usable shape, or None when the exporter did not answer."""
    if not (section or {}).get("ok"):
        return None
    view = {"bundle": None, "registered": None, "psconfig": {}}
    for name, labels, value in section.get("samples") or []:
        if name == "perfsonar_bundle":
            view["bundle"] = "%s %s" % (labels.get("type", "?"), labels.get("version", "?"))
        elif name == "perfsonar_host_registered":
            view["registered"] = value
        elif name.startswith("perfsonar_psconfig_"):
            rest = name[len("perfsonar_psconfig_"):]
            for kind in ("agent_start_time", "agent_end_time", "remote", "tasks", "agent"):
                if rest.endswith("_" + kind):
                    agent = view["psconfig"].setdefault(rest[:-len(kind) - 1], {"remotes": []})
                    if kind == "remote":
                        agent["remotes"].append(labels.get("url", ""))
                    elif kind == "tasks":
                        if "url" not in labels:
                            agent["tasks"] = value
                    elif kind == "agent":
                        agent["client_uuid"] = labels.get("client_uuid")
                    else:
                        agent[kind] = value
                    break
    return view


def _bundle_note(exporter):
    view = exporter_view(exporter)
    return " (%s)" % view["bundle"] if view and view["bundle"] else ""


def check_summary(section, exporter=None):
    if not section:
        return [(UNKNOWN, "No data from the special agent", "", [])]
    if not section.get("ok"):
        error = section.get("error") or "Toolkit summary not available"
        if exporter_view(exporter) is not None and "404" in error:
            # perfSONAR is dropping the toolkit summary (perhaps from 5.3); the exporter still answers
            return [(WARN, "Toolkit summary not served%s; host metrics come from the exporter" % _bundle_note(exporter),
                     error, [])]
        return [(CRIT, error, DOCS, [])]
    if section.get("source") == "osg-testpoint":
        return [(OK, "OSG testpoint metadata retrieved (/osg/testpoint.json)%s" % _bundle_note(exporter),
                 section.get("url", ""), [])]
    return [(OK, "Toolkit metadata successfully retrieved%s" % _bundle_note(exporter), section.get("url", ""), [])]


def check_http(section, exporter=None):
    if _data(section) is None and exporter_view(exporter) is None:
        return [(CRIT, "Toolkit homepage unreachable", DOCS, [])]
    return [(OK, "Toolkit homepage reachable", "", [])]


def _is_ip(text):
    try:
        ipaddress.ip_address(text.strip("[]"))
        return True
    except ValueError:
        return False


AUTO_PATH = "/pub/auto/"


def auto_url_name(url, config_hosts=CONFIG_HOSTS):
    """The host name an auto-URL asks for (".../pub/auto/<name>" on a pSConfig server, or by IP), else None."""
    parts = urlsplit(url if "://" in url else "https://" + url)
    path = parts.path.rstrip("/")
    if AUTO_PATH not in path or not (parts.hostname in config_hosts or _is_ip(parts.hostname or "")):
        return None
    return path[path.rindex(AUTO_PATH) + len(AUTO_PATH):].strip().lower() or None


def auto_url_for(url, name):
    """The same auto-URL, asking for `name`."""
    parts = urlsplit(url if "://" in url else "https://" + url)
    path = parts.path.rstrip("/")
    return "%s://%s%s%s" % (parts.scheme, parts.netloc, path[:path.rindex(AUTO_PATH) + len(AUTO_PATH)], name)


def configured_meshes(section, exporter=None):
    """The pSConfig URLs the host uses: from the exporter's pScheduler agent, else the toolkit summary.
    None when unreadable; "masked" when neither the exporter nor the summary answered."""
    view = exporter_view(exporter)
    if view is not None and "pscheduler" in view["psconfig"]:
        return view["psconfig"]["pscheduler"]["remotes"]
    data = _data(section)
    if data is None:
        return "masked"
    return data.get("templates" if "templates" in data else "meshes")


def host_names(section):
    """The monitored name and the host's other DNS names (canonical, reverse, the toolkit's external name)."""
    data = _data(section) or {}
    names = {(section or {}).get("host", ""), ((data.get("external_address") or {}).get("dns_name") or "").strip().lower()}
    names |= set((section or {}).get("names") or [])     # DNS names of the host (canonical, reverse), from the agent
    return names - {""}


def check_meshes(section, config_hosts=CONFIG_HOSTS, exporter=None):
    configured = configured_meshes(section, exporter)
    if configured == "masked":
        return [(UNKNOWN, "Masked by perfSONAR json summary", "", [])]
    if configured is None:
        return [(CRIT, "Unable to parse mesh configuration", DOCS, [])]
    if not configured:
        return [(CRIT, "No meshes configured", DOCS, [])]
    host = (section or {}).get("host", "")
    names = host_names(section)
    listing = "Configured: " + ", ".join(configured)
    matched = [(url, auto_url_name(url, config_hosts)) for url in configured]
    matched = [(url, name) for url, name in matched if name in names]
    if any(name == host for _url, name in matched) or (matched and not host):
        return [(OK, "Auto-URL configured correctly", listing, [])]
    if matched:
        # subscribed under another DNS name of the host (a CNAME target, the reverse name): fine when the
        # meshes list the host by that name. When they list it by the monitored name instead, the other
        # auto-URL is empty and the host runs no tests of its own while every check is green (KIT, Dec 2026)
        counts = (section or {}).get("auto_tasks") or {}
        for url, name in matched:
            if counts.get(url) != 0:
                note = "" if counts.get(url) is None else " (%s)" % count(counts[url], "task")
                return [(OK, "Auto-URL configured correctly",
                         "Subscribed as %s%s\n%s" % (name, note, listing), [])]
        own = auto_url_for(url, host)
        if counts.get(own):
            return [(WARN, "Auto-URL is for %s, which has no tasks: the host runs no tests of its own" % name,
                     "The meshes list the host as %s, not %s. Use its own auto-URL instead: %s (%s)\n%s\n%s"
                     % (host, name, own, count(counts[own], "task"), listing, DOCS), [])]
        # no tasks under either name: the host is in no mesh, which is not the subscription's fault
        return [(OK, "Auto-URL configured correctly",
                 "Subscribed as %s (no tasks under that name or as %s: the host is in no mesh)\n%s"
                 % (name, host, listing), [])]
    for url in configured:
        if "grid-deployment.web.cern.ch" in url:
            return [(CRIT, "Static/old URLs found in the mesh config", listing + "\n" + DOCS, [])]
        if "myosg.grid.iu.edu/pfmesh" in url:
            return [(CRIT, "Deprecated auto-URL configured", listing + "\n" + DOCS, [])]
    expected = "https://%s/pub/auto/%s (or the same path on %s)" % (config_hosts[0], host, ", ".join(config_hosts[1:]))
    return [(CRIT, "Auto-mesh URL is missing/incorrect", "Expected: %s\n%s\n%s" % (expected, listing, DOCS), [])]


def _node(section):
    return section if (section or {}).get("ok") else None


def hardware_from_node(node, target_memory=TARGET_MEMORY_GB):
    """The hardware check from node_exporter, for hosts that no longer serve the toolkit summary."""
    memory = round((node.get("mem_bytes") or 0) / 1024.0 ** 3)
    dmi = node.get("dmi") or {}
    vendor = " ".join(v for v in (dmi.get("sys_vendor") or dmi.get("system_vendor"), dmi.get("product_name")) if v)
    is_vm = any(k in vendor.lower() for k in ("vmware", "kvm", "qemu", "virtual", "xen", "openstack", "hvm"))
    nics = [(n, v) for n, v in (node.get("nics") or {}).items() if (v.get("speed_bytes") or 0) > 0]
    best = max(nics, key=lambda nv: nv[1].get("speed_bytes", 0)) if nics else None
    state, prefix = OK, ""
    if is_vm:
        prefix = "VM "
    elif memory and memory < target_memory:
        state, prefix = CRIT, "%sGB RAM (%s required) " % (memory, target_memory)
    nic = "%sGbps/%sMTU (%s)" % (best[1]["speed_bytes"] * 8 / 1e9, int(best[1].get("mtu") or 0), best[0]) if best else "--"
    summary = "%sCPU:%s RAM:%sGB NIC:%s" % (prefix, node.get("cpus") or "--", memory or "--", nic)
    details = "From node_exporter (no toolkit summary). %s; %s" % (vendor or "hardware unknown", node.get("os") or "OS unknown")
    return [(state, summary, details, [("mem_total_gb", memory)] if memory else [])]


def check_hardware(section, target_memory=TARGET_MEMORY_GB, node=None):
    data = _data(section)
    if data is None:
        if _node(node):
            return hardware_from_node(node, target_memory)
        return [(UNKNOWN, "Masked by perfSONAR json summary", "", [])]
    if "host_memory" not in data:
        return [(UNKNOWN, "Unable to parse information on installed memory (toolkit version too old?)", "", [])]
    memory = data["host_memory"]
    state, prefix = OK, ""
    if data.get("is_vm") not in (None, 0, "0", False):
        prefix = "VM "
    elif isinstance(memory, (int, float)) and memory < target_memory:
        state, prefix = CRIT, "%sGB RAM (%s required) " % (memory, target_memory)
    ext = data.get("external_address") or {}
    speed = ext.get("speed")
    net_speed = int(speed) if isinstance(speed, (int, float)) else 0
    summary = "%sCPU:%s/%scores/%sMhz RAM:%sGB NIC:%sGbps/%sMTU/%s" % (
        prefix, data.get("cpus", "1"), data.get("cpu_cores", "--"), data.get("cpu_speed", "--"), memory,
        net_speed / 1000000000.0, ext.get("mtu"), "IPv6 enabled" if ext.get("ipv6_address") else "IPv4 only")
    details = "External interface (speed, mtu, ipv4, ipv6, dns): %s, %s, %s, %s, %s" % (
        speed if speed is not None else "--", ext.get("mtu"), ext.get("ipv4_address"), ext.get("ipv6_address"),
        ext.get("dns_name"))
    metrics = [("mem_total_gb", memory)] if isinstance(memory, (int, float)) else []
    return [(state, summary, details, metrics)]


def check_pscheduler(section):
    if not section:
        return [(UNKNOWN, "No data from the special agent", "", [])]
    if not section.get("ok"):
        return [(CRIT, section.get("error") or "Error connecting to pscheduler API", "", [])]
    stats = section.get("stats") or {}
    metrics = [("pscheduler_" + name, stats[name]) for name in PSCHEDULER_METRICS if name in stats]
    details = ", ".join("%s: %s" % (name, stats[name]) for name in PSCHEDULER_METRICS if name in stats)
    source = "perfSONAR host exporter" if section.get("source") == "exporter" else "pScheduler API /stat"
    return [(OK, "pscheduler stats retrieved", "Source: %s\n%s" % (source, details), metrics)]


PSCONFIG_AGE_WARN, PSCONFIG_AGE_CRIT = 6 * 3600, 24 * 3600   # the agent normally runs every hour


def check_psconfig_agent(exporter, now):
    """Is the pSConfig pScheduler agent running, and does it have a remote configuration?"""
    if is_restricted(exporter):
        return _restricted_result("perfSONAR host exporter")
    view = exporter_view(exporter)
    if view is None:
        return [(UNKNOWN, "perfSONAR host exporter not available", "", [])]
    agent = view["psconfig"].get("pscheduler")
    if not agent:
        return [(CRIT, "No pSConfig pScheduler agent reported by the exporter", "", [])]
    remotes, tasks, end = agent.get("remotes") or [], agent.get("tasks"), agent.get("agent_end_time")
    details = "Remote configurations:\n" + "\n".join(remotes) if remotes else "No remote configurations"
    metrics = [("psconfig_remotes", len(remotes))]
    if tasks is not None:
        metrics.append(("psconfig_tasks", tasks))
    if end is None:
        return [(WARN, "pSConfig agent has not reported a completed run", details, metrics)]
    age = max(0.0, now - end)
    metrics.append(("psconfig_agent_age", age))
    state = CRIT if age > PSCONFIG_AGE_CRIT else WARN if age > PSCONFIG_AGE_WARN else OK
    summary = "Last pSConfig agent run %.1f h ago, %s" % (age / 3600.0, count(len(remotes), "remote configuration"))
    if not remotes:
        state = max(state, WARN)
        summary += " (none: this host gets no central mesh configuration)"
    return [(state, summary, details, metrics)]


def check_lookup_registration(exporter):
    view = exporter_view(exporter)
    if view is None:
        return [(UNKNOWN, "perfSONAR host exporter not available", "", [])]
    if view["registered"] is None:
        return [(UNKNOWN, "The exporter does not report Lookup Service registration", "", [])]
    if view["registered"] >= 1:
        return [(OK, "Registered in the perfSONAR Lookup Service", "", [])]
    # informational: WLCG/OSG require registration in WLCG CRIC, not in the Lookup Service
    return [(OK, "Not registered in the perfSONAR Lookup Service (not required; WLCG CRIC registration is)",
             "Hosts that do not register are missing from Lookup Service based tools and host lists.", [])]


# ---------------------------------------------------------------- node_exporter checks
PSCHEDULER_UNITS = ("pscheduler-scheduler.service", "pscheduler-runner.service", "pscheduler-archiver.service",
                    "pscheduler-ticker.service")
PSCONFIG_UNIT = "psconfig-pscheduler-agent.service"
# units that run once at boot: normally inactive; a failure means degraded tuning, not a broken host
ONESHOT_UNITS = ("perfsonar-configure_nic_parameters.service", "perfsonar-generate_motd.service",
                 "perfsonar-startup.service")


def check_units(node):
    """perfSONAR systemd units: failed is CRIT (WARN for the one-shot boot units: NIC tuning, motd,
    startup), a pScheduler unit missing or not active is CRIT, the pSConfig pScheduler agent not
    active is WARN. One-shot units being inactive is normal and no finding."""
    if is_restricted(node):
        return _restricted_result("node_exporter")
    if not _node(node):
        return [(UNKNOWN, "node_exporter not available", "", [])]
    units = node.get("units") or {}
    if not units:
        return [(UNKNOWN, "node_exporter reports no perfSONAR systemd units (systemd collector off?)", "", [])]
    crit, warn = [], []
    for unit, state in sorted(units.items()):
        if state == "failed":
            (warn if unit in ONESHOT_UNITS else crit).append("%s failed" % unit)
    for unit in PSCHEDULER_UNITS:
        if units.get(unit) is None:
            crit.append("%s missing" % unit)
        elif units[unit] not in ("active", "failed"):
            crit.append("%s %s" % (unit, units[unit]))
    if units.get(PSCONFIG_UNIT) not in ("active", "failed"):
        warn.append("%s %s" % (PSCONFIG_UNIT, units.get(PSCONFIG_UNIT) or "missing"))
    details = "\n".join("%s: %s" % (u, st) for u, st in sorted(units.items()))
    active = sum(1 for st in units.values() if st == "active")
    metrics = [("units_active", active), ("units_failed", sum(1 for st in units.values() if st == "failed"))]
    if crit:
        return [(CRIT, "; ".join(crit + warn), details, metrics)]
    if warn:
        return [(WARN, "; ".join(warn), details, metrics)]
    return [(OK, "%s active, pScheduler and pSConfig running" % count(active, "perfSONAR unit"), details, metrics)]


FS_WARN, FS_CRIT = 10.0, 5.0       # percent free


def filesystem_groups(filesystems):
    """[(mount, [other mounts], fs)], one entry per filesystem.

    A containerised toolkit (the OSG testpoint) sees one host disk at several bind mounts
    (/var/log, /var/lib/postgresql, /etc/resolv.conf, ...), and node_exporter reports each; so do
    btrfs subvolumes. Mounts of the same device are one filesystem, named after its shortest mount
    ("/" when present), which keeps the metric of a host with one mount per disk unchanged."""
    groups = {}
    for mount, fs in (filesystems or {}).items():
        size, avail = fs.get("size") or 0, fs.get("avail")
        if not size or avail is None:
            continue
        key = (fs.get("device"), fs.get("fstype"), size) if fs.get("device") else ("mount", mount)
        groups.setdefault(key, []).append((mount, fs))
    out = []
    for members in groups.values():
        mounts = sorted((m for m, _fs in members), key=lambda m: (len(m), m))
        fs = dict(members[0][1])
        fs["avail"] = min(f.get("avail") for _m, f in members)
        out.append((mounts[0], sorted(mounts[1:]), fs))
    return sorted(out)


def check_filesystems(node):
    if not _node(node):
        return [(UNKNOWN, "node_exporter not available", "", [])]
    rows, metrics, worst = [], [], None
    for mount, others, fs in filesystem_groups(node.get("filesystems")):
        size, avail = fs["size"], fs["avail"]
        free = 100.0 * avail / size
        where = fs.get("fstype")
        if others:
            where += ", %s, also mounted at %s" % (fs.get("device"), ", ".join(others))
        rows.append("%s: %.1f%% free (%.1f of %.1f GB, %s)" % (mount, free, avail / 1e9, size / 1e9, where))
        metrics.append(("fs_free_percent_" + (mount.strip("/").replace("/", "_") or "root"), round(free, 2)))
        if worst is None or free < worst[1]:
            worst = (mount, free)
    if not rows:
        return [(UNKNOWN, "node_exporter reports no local filesystems", "", [])]
    mount, free = worst
    state = CRIT if free < FS_CRIT else WARN if free < FS_WARN else OK
    if state == OK:
        return [(OK, "%s, least free: %s %.1f%%" % (count(len(rows), "filesystem"), mount, free), "\n".join(rows), metrics)]
    return [(state, "%s has %.1f%% free (warn < %.0f%%, crit < %.0f%%)" % (mount, free, FS_WARN, FS_CRIT),
             "\n".join(rows), metrics)]


def check_clock(node):
    if not _node(node):
        return [(UNKNOWN, "node_exporter not available", "", [])]
    if node.get("clock_synchronized") is None:
        return [(UNKNOWN, "node_exporter reports no clock status (timex collector off?)", "", [])]
    offset = node.get("clock_offset")
    metrics = [("clock_offset", offset)] if offset is not None else []
    if node["clock_synchronized"] >= 1:
        note = " (offset %.1f ms)" % (offset * 1000) if offset is not None else ""
        return [(OK, "Clock synchronized" + note, "", metrics)]
    return [(WARN, "Clock NOT synchronized (kernel timex status); latency results are unreliable", "", metrics)]
