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
