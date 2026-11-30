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
    assert len(rules) == 3
    for labels, state in (({"psetf/gocdb:yes"}, 0), ({"psetf/osg:yes"}, 0), ({"psetf/gocdb:yes", "psetf/osg:yes"}, 0),
                          (set(), 1)):
        matching = [r for r in rules if _matches(r[3], labels | {"cmk/site:psetf"})]
        assert len(matching) == 1, labels
        command = ast.literal_eval(matching[0][2])["command_line"]
        assert command.startswith("check_dummy %d '" % state)
        # Nagios: "!" separates command arguments and ";" starts a comment
        assert "!" not in command and ";" not in command and "$" not in command


def test_conditions_never_start_with_not():
    for rule in site_setup.RULES:
        for group in ((rule[3] or {}).get("host_label_groups") or []):
            assert group["label_group"][0]["operator"] == "and", rule[1]
