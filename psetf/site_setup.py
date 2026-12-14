"""One-time (idempotent) CheckMK configuration for psetf: the rules that attach the checks.

Rules are found by their description; a rule that exists keeps its conditions and gets the value
from here, so this is safe to run again after a change here (add a new rule with a new description).
Rules listed in RETIRED are deleted.

Run:  python3 -m psetf.site_setup --config /etc/psetf/discovery.json [--dry-run]
"""
import argparse
import ast
import json
import logging
import sys
import time

from .checkmk import CheckMK
from .discovery import FOLDER, _secret

log = logging.getLogger("psetf")


def label_condition(label):
    return {"host_label_groups": [{"operator": "and", "label_group": [{"operator": "and", "label": label}]}]}


# the MKP installs libexec/ under local/lib/python3/cmk_addons/plugins/perfsonar; Nagios runs the
# command through the shell, so the quotes keep an empty address as an argument
HOST_CHECK = ("$USER4$/local/lib/python3/cmk_addons/plugins/perfsonar/libexec/check_perfsonar_host "
              "$USER1$ '$_HOSTADDRESS_4$' '$_HOSTADDRESS_6$'")

# maddash.aglt2.org: the perfSONAR measurements in Grafana, anonymous (psetf is behind CILogon).
# The Endpoint Pair Explorer is the hand-made dashboard every maddash matrix cell links to; its uid
# does not change when the agent regenerates the mesh dashboards. CheckMK expands $HOSTNAME$.
MADDASH_HOST_URL = ("https://maddash.aglt2.org/d/fec86gfkq9loge/perfsonar-endpoint-pair-explorer"
                    "?var-source=$HOSTNAME$")

def labels_condition(*labels):
    """Hosts with all `labels`; a label written "!name:value" must be absent."""
    return {"host_label_groups": [{"operator": "and", "label_group": [
        {"operator": "not", "label": label[1:]} if label.startswith("!") else {"operator": "and", "label": label}
        for label in labels]}]}


# WLCG CRIC is the source of truth for perfSONAR hosts (agreed Sept 2026); GOCDB and OSG Topology
# (formerly OIM) are only the fallback for hosts CRIC does not list. Discovery sets psetf/cric to
# yes, inactive, missing (a WLCG host) or not-wlcg (no warning) every 6 h, and psetf/gocdb / psetf/osg when a fallback registration is
# used. Exactly one of these rules gives each host the service (cmk/site:psetf, which every host
# has, keeps a "not" from being the first condition). The texts go through check_dummy: no "!",
# ";", "$" or "'".
REGISTRATION_SERVICE = "perfSONAR registration"
REGISTRATION = [
    ("in WLCG CRIC", 0, "Registered in WLCG CRIC as an active perfSONAR service", ("psetf/cric:yes",)),
    ("in WLCG CRIC but not active", 1, "WLCG CRIC lists this host, but none of its perfSONAR services is active. "
     "psetf monitors it because a mesh includes it: activate it in WLCG CRIC or take it out of the meshes",
     ("psetf/cric:inactive",)),
    ("not in WLCG CRIC, in GOCDB", 1, "Not in WLCG CRIC, the source of truth for perfSONAR hosts. Registered only "
     "in GOCDB: please add it to WLCG CRIC, or remove it from GOCDB if the host is retired",
     ("psetf/cric:missing", "psetf/gocdb:yes")),
    ("not in WLCG CRIC, in OSG Topology", 1, "Not in WLCG CRIC, the source of truth for perfSONAR hosts. Registered "
     "only in OSG Topology (formerly OIM): please add it to WLCG CRIC, or remove it from OSG Topology if the "
     "host is retired",
     ("psetf/cric:missing", "psetf/osg:yes", "!psetf/gocdb:yes")),
    ("not registered", 1, "Not registered in WLCG CRIC, GOCDB or OSG Topology (OIM). WLCG sites must register "
     "their perfSONAR hosts in WLCG CRIC", ("psetf/cric:missing", "!psetf/gocdb:yes", "!psetf/osg:yes")),
    ("not a WLCG host", 0, "Not in WLCG CRIC, and not a WLCG host (no WLCG mesh, GOCDB entry or LHC VO in "
     "OSG Topology), so WLCG CRIC registration is not required", ("psetf/cric:not-wlcg",)),
    ("CRIC unreadable", 3, "WLCG CRIC could not be read at the last discovery, so the registration is unknown",
     ("cmk/site:psetf", "!psetf/cric:yes", "!psetf/cric:inactive", "!psetf/cric:missing", "!psetf/cric:not-wlcg")),
]


def registration_rules():
    return [("custom_checks", "psetf: %s, %s" % (REGISTRATION_SERVICE, what),
             repr({"service_description": REGISTRATION_SERVICE, "command_line": "check_dummy %d '%s'" % (state, text)}),
             labels_condition(*labels))
            for what, state, text, labels in REGISTRATION]


# rules of earlier versions, deleted when found (by ruleset and description)
RETIRED = [
    ("custom_checks", "psetf: perfSONAR registration: GOCDB/OIM, registered in GOCDB"),
    ("custom_checks", "psetf: perfSONAR registration: GOCDB/OIM, registered in OSG Topology"),
    ("custom_checks", "psetf: perfSONAR registration: GOCDB/OIM, not registered"),
    ("extra_service_conf:check_interval", "psetf: GOCDB/OIM registration hourly"),
]


RULES = [
    # (ruleset, description, value_raw, conditions)
    # Host state = can we open the toolkit's HTTPS port (ping is often filtered); ping stays as a
    # service, so "443 up but ping lost" vs "both down" hints at a firewall rather than a dead host.
    # Over IPv4, or else IPv6 (libexec/check_perfsonar_host): some sites filter 443 on one family
    # only, and CheckMK's ('tcp', 443) tried the primary address alone (4 hosts down with every check
    # OK, Nov 2026). The description is unchanged so the existing rule is updated, not duplicated.
    ("host_check_commands", "psetf: host is up when the toolkit's HTTPS port (443) accepts connections",
     repr(("custom", HOST_CHECK)), None),
    # the host's notes icon opens its measurements on maddash, with the host as source (pick a destination there)
    ("extra_host_conf:notes_url", "psetf: link each host to its measurements on maddash (Endpoint Pair Explorer)",
     repr(MADDASH_HOST_URL), None),
    ("active_checks:icmp", "psetf: PING service (kept for firewall hints; the host check is TCP 443)",
     "{}", None),
    # On dual-stack hosts CheckMK adds its own "PING IPv6" with a ping-only template that drops the
    # performance data (no graphs). A service of that name from this rule replaces it, with graphs.
    ("active_checks:icmp", "psetf: PING IPv6 on dual-stack hosts (with graphs, replacing CheckMK's own)",
     repr({"description": "PING IPv6", "address": "all_ipv6addresses"}),
     {"host_label_groups": [{"operator": "and", "label_group": [{"operator": "and", "label": "psetf/ipv4:yes"},
                                                                 {"operator": "and", "label": "psetf/ipv6:yes"}]}]}),
    ("special_agents:perfsonar", "psetf: perfSONAR toolkit special agent for all discovered hosts",
     "{'timeout': 60.0}", None),
    # the special agent runs with the "Check_MK" service: every 60 min, as check_ps did on the ETF psetf
    ("extra_service_conf:check_interval", "psetf: run the perfSONAR special agent every 60 minutes",
     "60.0", {"service_description": {"match_on": ["Check_MK$"], "operator": "one_of"}}),
    # pscheduler troubleshoot over the REST API, daily as on the ETF psetf. The check stops itself at
    # 240 s; the site's Nagios service_check_timeout must be above that (etc/nagios/nagios.d/tuning.cfg,
    # 300 on staging; not settable through the REST API).
    ("active_checks:perfsonar_diags", "psetf: pScheduler diagnostics (troubleshoot with idle test) on all hosts",
     "{'limit': 240.0}", None),
    ("extra_service_conf:check_interval", "psetf: pScheduler diagnostics once a day",
     "1440.0", {"service_description": {"match_on": ["perfSONAR services: pscheduler diags$"], "operator": "one_of"}}),
    # The one-minute network checks change state only after 3 failed attempts in a row (retried every
    # minute): with one attempt, a lossy path made every flip a hard alert (about 1000 a day from
    # PING IPv6 on 4 hosts, Nov 2026). The ETF psetf checked its port services every 15 minutes with
    # 3 to 5 attempts.
    ("extra_service_conf:max_check_attempts", "psetf: 3 attempts before a state change for the one-minute network checks",
     "3", {"service_description": {"match_on": ["PING$", "PING IPv6$", "perfSONAR services: owamp$",
                                                "perfSONAR services: owamp IPv6$", "perfSONAR services: web/https IPv6$"],
                                   "operator": "one_of"}}),
    ("custom_checks", "psetf: owamp port on latency hosts",
     repr({"service_description": "perfSONAR services: owamp",
           "command_line": "check_tcp -H $HOSTADDRESS$ -p 861"}),
     label_condition("psetf/latency:yes")),
    # owamp per address family: some sites filter 861 on IPv4 but not IPv6 (t2-pfsn2.jinr.ru,
    # sampaps01.if.usp.br, Nov 2026); the ETF check connected by name and so only ever saw IPv6
    ("custom_checks", "psetf: owamp port over IPv6 on latency hosts with an IPv6 address",
     repr({"service_description": "perfSONAR services: owamp IPv6",
           "command_line": "check_tcp -6 -H $_HOSTADDRESS_6$ -p 861"}),
     {"host_label_groups": [{"operator": "and", "label_group": [{"operator": "and", "label": "psetf/latency:yes"},
                                                                 {"operator": "and", "label": "psetf/ipv6:yes"}]}]}),
    ("custom_checks", "psetf: toolkit web over IPv6 on hosts with an IPv6 address",
     repr({"service_description": "perfSONAR services: web/https IPv6",
           "command_line": "check_tcp -6 -H $_HOSTADDRESS_6$ -p 443"}),
     label_condition("psetf/ipv6:yes")),
] + registration_rules() + [
    # the registration labels change at most every 6 h (discovery); no need to check every minute
    ("extra_service_conf:check_interval", "psetf: perfSONAR registration hourly",
     "60.0", {"service_description": {"match_on": [REGISTRATION_SERVICE + "$"], "operator": "one_of"}}),
]


def _same_value(a, b):
    try:
        return ast.literal_eval(a) == ast.literal_eval(b)
    except (ValueError, SyntaxError):
        return a == b


def run(config, dry_run=False, cmk=None):
    cmk = cmk or CheckMK(config["api_url"], config["api_user"], _secret(config), verify=config.get("verify_tls", True))
    created = []
    for ruleset, description, value_raw, conditions in RULES:
        existing = [r for r in cmk.rules(ruleset)
                    if ((r.get("extensions") or {}).get("properties") or {}).get("description") == description]
        if existing:
            current = ((existing[0].get("extensions") or {}).get("value_raw") or "").strip()
            if _same_value(current, value_raw):
                log.info("rule exists: %s", description)
                continue
            log.info("%s rule value: %s (%s -> %s)", "would update" if dry_run else "updating", description,
                     current, value_raw)
            if not dry_run:
                cmk.update_rule(existing[0]["id"], value_raw)
            created.append(description)
            continue
        log.info("%s rule: %s", "would create" if dry_run else "creating", description)
        if not dry_run:
            cmk.create_rule(ruleset, FOLDER, value_raw, description, conditions)
        created.append(description)
    for ruleset, description in RETIRED:
        for rule in cmk.rules(ruleset):
            if ((rule.get("extensions") or {}).get("properties") or {}).get("description") == description:
                log.info("%s retired rule: %s", "would delete" if dry_run else "deleting", description)
                if not dry_run:
                    cmk.delete_rule(rule["id"])
                created.append(description)
    if created and not dry_run:
        # let CheckMK 2.5's automation-helper reload after the rule change before activating
        # (an activation started inside that window can be lost; see discovery.run)
        time.sleep(config.get("settle_seconds", 20))
        cmk.activate(config["site"], wait=config.get("activation_timeout", 600))
    return created


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(args.config) as f:
        run(json.load(f), dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
