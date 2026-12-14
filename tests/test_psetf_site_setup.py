"""Tests for the site rules (psetf/site_setup.py)."""
import ast

from psetf import site_setup


def test_hosts_link_to_maddash_with_the_host_as_source():
    rule = [r for r in site_setup.RULES if r[0] == "extra_host_conf:notes_url"]
    assert len(rule) == 1 and rule[0][3] is None            # every host
    url = ast.literal_eval(rule[0][2])
    assert url.startswith("https://maddash.aglt2.org/d/fec86gfkq9loge/")
    assert url.endswith("?var-source=$HOSTNAME$")


def test_rule_descriptions_are_unique():
    # rules are found by description: a duplicate would make one of them unreachable
    descriptions = [r[1] for r in site_setup.RULES]
    assert len(descriptions) == len(set(descriptions))


def _matches(condition, labels):
    """CheckMK's evaluation of one host_label_groups condition (and / not, one group)."""
    (group,) = condition["host_label_groups"]
    return all((item["label"] in labels) == (item["operator"] == "and") for item in group["label_group"])


def test_every_host_gets_exactly_one_registration_service():
    rules = [r for r in site_setup.RULES if r[0] == "custom_checks"
             and ast.literal_eval(r[2])["service_description"] == site_setup.REGISTRATION_SERVICE]
    assert len(rules) == 7
    for labels, state, words in (
            ({"psetf/cric:yes"}, 0, "Registered in WLCG CRIC"),
            ({"psetf/cric:inactive"}, 1, "none of its perfSONAR services is active"),
            ({"psetf/cric:missing", "psetf/gocdb:yes"}, 1, "only in GOCDB"),
            ({"psetf/cric:missing", "psetf/gocdb:yes", "psetf/osg:yes"}, 1, "only in GOCDB"),
            ({"psetf/cric:missing", "psetf/osg:yes"}, 1, "remove it from OSG Topology if the host is retired"),
            ({"psetf/cric:missing", "psetf/gocdb:yes", "psetf/osg:no"}, 1, "remove it from GOCDB if the host is retired"),
            ({"psetf/cric:missing"}, 1, "Not registered in WLCG CRIC, GOCDB or OSG Topology"),
            ({"psetf/cric:not-wlcg"}, 0, "not a WLCG host"),
            ({"psetf/cric:not-wlcg", "psetf/osg:yes"}, 0, "not a WLCG host"),
            (set(), 3, "could not be read"),                         # CRIC unreadable: no psetf/cric label
            ({"psetf/gocdb:yes"}, 3, "could not be read")):
        matching = [r for r in rules if _matches(r[3], labels | {"cmk/site:psetf"})]
        assert len(matching) == 1, labels
        command = ast.literal_eval(matching[0][2])["command_line"]
        assert command.startswith("check_dummy %d '" % state) and words in command, labels
        # Nagios: "!" separates command arguments and ";" starts a comment; the text is single-quoted
        assert "!" not in command and ";" not in command and "$" not in command
        assert command.count("'") == 2


def test_the_old_gocdb_oim_registration_rules_are_retired():
    current = {(r[0], r[1]) for r in site_setup.RULES}
    assert len(site_setup.RETIRED) == 4 and not current & set(site_setup.RETIRED)
    assert ("custom_checks", "psetf: perfSONAR registration: GOCDB/OIM, not registered") in site_setup.RETIRED


class FakeRules(object):
    def __init__(self, rules):
        self.rules_by_set, self.deleted, self.created, self.updated = rules, [], [], []

    def rules(self, ruleset):
        return self.rules_by_set.get(ruleset, [])

    def create_rule(self, ruleset, folder, value_raw, description, conditions=None):
        self.created.append(description)

    def update_rule(self, rule_id, value_raw):
        self.updated.append(rule_id)

    def delete_rule(self, rule_id):
        self.deleted.append(rule_id)

    def activate(self, site, wait=600):
        return {}


def test_run_deletes_retired_rules_and_a_dry_run_does_not():
    old = {"id": "r1", "extensions": {"properties": {"description": "psetf: GOCDB/OIM registration hourly"}}}
    cmk = FakeRules({"extra_service_conf:check_interval": [old]})
    changed = site_setup.run({"site": "psetf", "settle_seconds": 0}, dry_run=True, cmk=cmk)
    assert "psetf: GOCDB/OIM registration hourly" in changed and cmk.deleted == []
    site_setup.run({"site": "psetf", "settle_seconds": 0}, cmk=cmk)
    assert cmk.deleted == ["r1"]


def test_conditions_never_start_with_not():
    for rule in site_setup.RULES:
        for group in ((rule[3] or {}).get("host_label_groups") or []):
            assert group["label_group"][0]["operator"] == "and", rule[1]
