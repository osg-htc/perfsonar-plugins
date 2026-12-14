"""Tests for phase 2 discovery (psetf.sources, psetf.discovery) without network or CheckMK."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from psetf import discovery, sources  # noqa: E402

GOCDB = """<results>
 <SERVICE_ENDPOINT><HOSTNAME>lat.example.eu</HOSTNAME><SERVICE_TYPE>net.perfSONAR.Latency</SERVICE_TYPE></SERVICE_ENDPOINT>
 <SERVICE_ENDPOINT><HOSTNAME>Both.example.eu</HOSTNAME><SERVICE_TYPE>net.perfSONAR.Latency</SERVICE_TYPE></SERVICE_ENDPOINT>
 <SERVICE_ENDPOINT><HOSTNAME>both.example.eu</HOSTNAME><SERVICE_TYPE>net.perfSONAR.Bandwidth</SERVICE_TYPE></SERVICE_ENDPOINT>
 <SERVICE_ENDPOINT><HOSTNAME>ce.example.eu</HOSTNAME><SERVICE_TYPE>CREAM-CE</SERVICE_TYPE></SERVICE_ENDPOINT>
</results>"""

TOPOLOGY = """<ResourceSummary><ResourceGroup><Resources>
 <Resource><FQDN>bw.example.edu</FQDN><Services>
   <Service><Name>net.perfSONAR.Bandwidth</Name></Service></Services></Resource>
 <Resource><FQDN>alias.example.edu</FQDN><Services>
   <Service><Name>net.perfSONAR.Latency</Name><Details><endpoint>real-lat.example.edu</endpoint></Details></Service>
   <Service><Name>XRootD</Name></Service></Services>
   <VOOwnership><Ownership><Percent>100</Percent><VO>ATLAS</VO></Ownership></VOOwnership></Resource>
</Resources></ResourceGroup></ResourceSummary>"""


def template(tasks, hosts):
    addresses, groups, tests, out = {}, {}, {}, {}
    for name, (members, test_type) in tasks.items():
        for h in members:
            addresses[h] = {"address": h}
        groups[name] = {"type": "mesh", "addresses": [{"name": h} for h in members]}
        tests[name] = {"type": test_type, "spec": {}}
        out[name] = {"group": name, "test": name}
    return json.dumps({"addresses": addresses, "groups": groups, "tests": tests, "tasks": out,
                       "hosts": {h: {} for h in hosts}})


def test_registries_are_parsed_by_service_type():
    assert sources.gocdb_hosts(GOCDB) == {"lat.example.eu": {"latency"},
                                          "both.example.eu": {"latency", "bandwidth"}}
    assert sources.topology_hosts(TOPOLOGY) == {"bw.example.edu": {"bandwidth"},
                                                "real-lat.example.edu": {"latency"}}


CRIC = json.dumps({
    "S-PerfSonar-Latency-lat": {"type": "PerfSonar", "endpoint": "Lat.example.eu", "flavour": "Latency",
                                "state": "ACTIVE", "status": "production", "rcsite_state": "ACTIVE"},
    "S-PerfSonar-Bandwidth-cric": {"type": "PerfSonar", "endpoint": "https://cric-bw.example.org:443/",
                                   "flavour": "Bandwidth", "state": "ACTIVE", "status": None},
    "S-PerfSonar-Latency-cric": {"type": "PerfSonar", "endpoint": "cric-bw.example.org", "flavour": "Latency",
                                 "state": "ACTIVE", "status": "DISABLED"},
    "S-PerfSonar-Bandwidth-bw": {"type": "PerfSonar", "endpoint": "bw.example.edu", "flavour": "Bandwidth",
                                 "state": "DISABLED", "status": "production"},
    "S-PerfSonar-Latency-gone": {"type": "PerfSonar", "endpoint": "gone.example.org", "flavour": "Latency",
                                 "state": "DELETED"},
    "S-PerfSonar-Latency-site": {"type": "PerfSonar", "endpoint": "closed.example.org", "flavour": "Latency",
                                 "state": "ACTIVE", "status": "production", "rcsite_state": "DISABLED"}})


def test_cric_lists_every_host_with_tags_only_from_active_services():
    assert sources.cric_hosts(CRIC) == {"lat.example.eu": {"latency"}, "cric-bw.example.org": {"bandwidth"},
                                        "bw.example.edu": set(), "gone.example.org": set(),
                                        "closed.example.org": set()}


def test_cric_is_the_source_of_truth_and_gocdb_osg_only_a_fallback():
    meshes = {"US-ATLAS": {"bw.example.edu": {"bandwidth"},            # CRIC: disabled, but in a mesh
                           "only-mesh.example.org": {"latency"}},
              "DUNE": {"dune.example.org": {"latency"}},                # not a WLCG mesh
              "WLCG-CMS-BANDWIDTH": {"cms.example.org": {"bandwidth"}}}
    wlcg_osg = set()
    registered = {"cric": sources.cric_hosts(CRIC), "gocdb": sources.gocdb_hosts(GOCDB),
                  "osg": sources.topology_hosts(TOPOLOGY, wlcg_osg)}
    assert wlcg_osg == {"real-lat.example.edu"}                         # ATLAS-owned resource
    registered["gocdb"]["gone.example.org"] = {"latency"}              # CRIC: deleted; GOCDB is ignored
    hosts = discovery.desired_hosts(meshes, registered, lambda h: (True, False), wlcg_registered=wlcg_osg)
    assert sorted(hosts) == ["both.example.eu", "bw.example.edu", "cms.example.org", "cric-bw.example.org",
                             "dune.example.org", "lat.example.eu", "only-mesh.example.org", "real-lat.example.edu"]
    # in CRIC and GOCDB: CRIC's types and label only
    assert hosts["lat.example.eu"] == {"psetf/latency": "yes", "psetf/cric": "yes", "psetf/ipv4": "yes"}
    assert hosts["cric-bw.example.org"] == {"psetf/bandwidth": "yes", "psetf/cric": "yes", "psetf/ipv4": "yes"}
    # CRIC has it disabled; OSG Topology's registration is not used, the mesh keeps it monitored
    assert hosts["bw.example.edu"] == {"psetf/bandwidth": "yes", "psetf/mesh/us-atlas": "yes",
                                       "psetf/cric": "inactive", "psetf/ipv4": "yes"}
    # not in CRIC: the fallback registries, flagged
    assert hosts["both.example.eu"] == {"psetf/latency": "yes", "psetf/bandwidth": "yes", "psetf/gocdb": "yes",
                                        "psetf/cric": "missing", "psetf/ipv4": "yes"}
    assert hosts["real-lat.example.edu"]["psetf/osg"] == "yes" and hosts["real-lat.example.edu"]["psetf/cric"] == "missing"
    assert hosts["only-mesh.example.org"] == {"psetf/latency": "yes", "psetf/mesh/us-atlas": "yes",
                                              "psetf/cric": "missing", "psetf/ipv4": "yes"}
    assert hosts["cms.example.org"]["psetf/cric"] == "missing"         # WLCG mesh, by pattern
    # not in CRIC and not WLCG: no warning
    assert hosts["dune.example.org"]["psetf/cric"] == "not-wlcg"
    assert hosts["bw.example.edu"]["psetf/cric"] == "inactive"
    # an OSG Topology host not owned by an LHC VO and in no WLCG mesh
    plain = discovery.desired_hosts({}, {"cric": {}, "osg": {"osg.example.edu": {"latency"}}},
                                    lambda h: (True, False))
    assert plain["osg.example.edu"]["psetf/cric"] == "not-wlcg"


def test_hosts_and_labels_follow_the_ncgx_plugin_rules():
    meshes = {"US-ATLAS": {"lat.example.eu": {"bandwidth"},          # registered: registry wins
                           "only-lat.example.org": {"latency"},      # unregistered: typed by mesh
                           "untasked.example.org": set(),            # no task: bandwidth
                           "ps.es.net": {"latency"},                 # unregistered ESnet: skipped
                           "nodns.example.org": {"latency"}},        # does not resolve: skipped
              "DUNE": {"only-lat.example.org": {"latency"}}}
    registered = {"gocdb": sources.gocdb_hosts(GOCDB), "osg": sources.topology_hosts(TOPOLOGY)}

    def resolver(host):   # (IPv4, IPv6)
        return host not in ("nodns.example.org", "v6only.example.eu"), host in ("both.example.eu", "v6only.example.eu")

    registered["gocdb"]["v6only.example.eu"] = {"bandwidth"}

    hosts = discovery.desired_hosts(meshes, registered, resolver)
    assert sorted(hosts) == ["both.example.eu", "bw.example.edu", "lat.example.eu", "only-lat.example.org",
                             "real-lat.example.edu", "untasked.example.org", "v6only.example.eu"]
    assert hosts["lat.example.eu"] == {"psetf/latency": "yes", "psetf/mesh/us-atlas": "yes", "psetf/gocdb": "yes",
                                       "psetf/ipv4": "yes"}
    assert hosts["both.example.eu"] == {"psetf/latency": "yes", "psetf/bandwidth": "yes",
                                        "psetf/gocdb": "yes", "psetf/ipv4": "yes", "psetf/ipv6": "yes"}
    assert hosts["only-lat.example.org"] == {"psetf/latency": "yes", "psetf/mesh/dune": "yes",
                                             "psetf/mesh/us-atlas": "yes", "psetf/ipv4": "yes"}
    assert hosts["untasked.example.org"] == {"psetf/bandwidth": "yes", "psetf/mesh/us-atlas": "yes", "psetf/ipv4": "yes"}
    assert [discovery.address_family(hosts[h]) for h in ("lat.example.eu", "both.example.eu", "v6only.example.eu")] \
        == ["ip-v4-only", "ip-v4v6", "ip-v6-only"]


def test_plan_creates_updates_and_keeps_labels_set_by_hand():
    desired = {"new.example.org": {"psetf/bandwidth": "yes", "psetf/ipv4": "yes"},
               "same.example.org": {"psetf/latency": "yes", "psetf/ipv4": "yes"},
               "changed.example.org": {"psetf/latency": "yes", "psetf/ipv4": "yes", "psetf/ipv6": "yes"}}
    tags = {"tag_agent": "special-agents", "tag_snmp_ds": "no-snmp"}
    existing = {"same.example.org": dict(tags, labels={"psetf/latency": "yes", "psetf/ipv4": "yes"},
                                         tag_address_family="ip-v4-only"),
                "changed.example.org": dict(tags, labels={"psetf/latency": "yes", "psetf/ipv4": "yes", "owner": "shawn"},
                                            tag_address_family="ip-v4-only")}
    p = discovery.plan(desired, existing, {})
    assert list(p["create"]) == ["new.example.org"]
    assert p["create"]["new.example.org"]["tag_agent"] == "special-agents"
    assert p["create"]["new.example.org"]["tag_address_family"] == "ip-v4-only"
    assert p["update"] == {"changed.example.org": {"labels": {"owner": "shawn", "psetf/latency": "yes",
                                                              "psetf/ipv4": "yes", "psetf/ipv6": "yes"},
                                                   "tag_address_family": "ip-v4v6"}}
    assert p["delete"] == [] and p["missing"] == {}


def test_hosts_are_deleted_only_after_missing_several_runs():
    existing = {"h%d.example.org" % i: {"labels": {}} for i in range(20)}
    desired = {h: {} for h in existing if h != "h0.example.org"}
    missing = {}
    for run in (1, 2):
        p = discovery.plan(desired, existing, missing, delete_after=3)
        assert p["delete"] == [] and p["missing"] == {"h0.example.org": run}
        missing = p["missing"]
    p = discovery.plan(desired, existing, missing, delete_after=3)
    assert p["delete"] == ["h0.example.org"] and p["missing"] == {}
    # back again before the limit: its count is forgotten
    assert discovery.plan(dict(desired, **{"h0.example.org": {}}), existing, {"h0.example.org": 2})["missing"] == {}


def test_a_changed_agent_tag_is_updated():
    old = {"h.example.org": {"labels": {"psetf/ipv4": "yes"}, "tag_address_family": "ip-v4-only",
                             "tag_agent": "no-agent", "tag_snmp_ds": "no-snmp"}}
    assert discovery.plan({"h.example.org": {"psetf/ipv4": "yes"}}, old, {})["update"] == \
        {"h.example.org": {"tag_agent": "special-agents"}}


def test_mass_deletion_is_refused():
    existing = {"h%d.example.org" % i: {"labels": {}} for i in range(10)}
    p = discovery.plan({"h0.example.org": {}}, existing, {h: 5 for h in existing}, max_delete_fraction=0.2)
    assert p["delete"] == [] and p["delete_blocked"]
    assert len(p["missing"]) == 9                          # still counted, deleted once sources recover


class FakeCheckMK(object):
    def __init__(self, hosts):
        self.existing, self.calls = hosts, []

    def ensure_folder(self, name, title):
        self.calls.append(("folder", name))

    def hosts(self, folder):
        return self.existing

    def create_hosts(self, folder, hosts):
        self.calls.append(("create", sorted(hosts)))

    def update_hosts(self, hosts):
        self.calls.append(("update", sorted(hosts)))

    def delete_hosts(self, names):
        self.calls.append(("delete", sorted(names)))

    def discover_services(self, hosts):
        self.calls.append(("discover", sorted(hosts)))

    def activate(self, site, wait=600):
        self.calls.append(("activate", site))
        return {}


def test_run_end_to_end_with_a_failing_mesh_and_registry(tmp_path):
    index = json.dumps([{"include": ["https://pwa.example/pub/config/good"]},
                        {"include": ["pwa.example/pub/config/broken"]}])
    bodies = {"https://pwa.example/pub/config/": index,
              "https://pwa.example/pub/config/good": template({"L": (["a.example.org"], "latencybg")},
                                                              ["a.example.org"]),
              "https://gocdb.example/?m=x&service_type=net.perfSONAR.Bandwidth": GOCDB,
              "https://gocdb.example/?m=x&service_type=net.perfSONAR.Latency": GOCDB}

    def fetcher(url):
        if url not in bodies:
            raise IOError("HTTP 500 for " + url)
        return bodies[url]

    config = {"mesh_index": "https://pwa.example/pub/config/", "gocdb": "https://gocdb.example/?m=x",
              "osg_topology": "https://topology.example/", "site": "psetf", "state_dir": str(tmp_path),
              "settle_seconds": 0}
    cmk = FakeCheckMK({"old.example.org": {"labels": {"psetf/bandwidth": "yes"}}})
    changes = discovery.run(config, cmk=cmk, fetcher=fetcher, resolver=lambda h: (True, False))
    assert sorted(changes["create"]) == ["a.example.org", "both.example.eu", "lat.example.eu"]
    assert changes["missing"] == {"old.example.org": 1}
    assert ("activate", "psetf") in cmk.calls
    assert ("discover", ["a.example.org", "both.example.eu", "lat.example.eu"]) in cmk.calls
    saved = json.load(open(str(tmp_path / "meshes.json")))
    assert saved == {"GOOD": {"a.example.org": ["latency"]}}  # the broken mesh had no cache: skipped

    dry = discovery.run(config, dry_run=True, cmk=FakeCheckMK({}), fetcher=fetcher, resolver=lambda h: (True, False))
    assert sorted(dry["create"]) == ["a.example.org", "both.example.eu", "lat.example.eu"]


def test_run_uses_cric_and_keeps_its_last_good_copy(tmp_path, caplog):
    index = json.dumps([{"include": ["https://pwa.example/pub/config/wlcg-atlas"]}])
    bodies = {"https://pwa.example/pub/config/": index,
              "https://pwa.example/pub/config/wlcg-atlas": template({"L": (["a.example.org"], "latencybg")}, []),
              "https://cric.example/": CRIC}
    calls = []

    def fetcher(url, **kw):
        calls.append((url, kw))
        if url not in bodies:
            raise IOError("HTTP 500 for " + url)
        return bodies[url]

    config = {"mesh_index": "https://pwa.example/pub/config/", "cric": "https://cric.example/",
              "cric_ca_file": "/etc/cern-root.pem", "site": "psetf", "state_dir": str(tmp_path), "settle_seconds": 0}
    changes = discovery.run(config, cmk=FakeCheckMK({}), fetcher=fetcher, resolver=lambda h: (True, False))
    assert ("https://cric.example/", {"verify": "/etc/cern-root.pem"}) in calls
    assert changes["create"]["a.example.org"]["labels"]["psetf/cric"] == "missing"
    assert changes["create"]["lat.example.eu"]["labels"]["psetf/cric"] == "yes"
    assert "WLCG hosts have no WLCG CRIC entry: a.example.org" in caplog.text
    # CRIC down: the saved copy keeps every label as it was
    del bodies["https://cric.example/"]
    existing = {h: {"labels": a["labels"], "tag_address_family": a["tag_address_family"],
                    "tag_agent": a["tag_agent"], "tag_snmp_ds": a["tag_snmp_ds"]} for h, a in changes["create"].items()}
    again = discovery.run(config, cmk=FakeCheckMK(existing), fetcher=fetcher, resolver=lambda h: (True, False))
    assert again["create"] == {} and again["update"] == {} and again["missing"] == {}
