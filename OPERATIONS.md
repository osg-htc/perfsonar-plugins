# Operating psetf

Day-to-day work on psetf: looking at one host, running a check by hand, changing configuration, and checking the exporter. [RELEASING.md](RELEASING.md) describes what runs where, and how to deploy a release.

## Getting in

```
ssh root@psetf
podman exec -it psetf2_checkmk su - psetf      # a shell as the site user
```

The `cmk`, `lq` and `python3 -m ...` commands below run in that shell. The discovery commands run on the host, as root.

## One host

**See what the special agent collects** (it runs the agent now, about 5–40 s):
```
cmk -d HOST
```
The output is one JSON section per source: `perfsonar_summary` (toolkit summary or testpoint), `perfsonar_pscheduler`, `perfsonar_exporter` (perfSONAR host exporter), `perfsonar_node` (node_exporter), and `perfsonar_testpoint` (OSG testpoints only). `"ok": false` and an `"error"` show which source failed and why, for example HTTP 403 from an exporter.

**Run the agent and the checks, without changing anything in the monitoring:**
```
cmk -nv HOST                                                  # all services
cmk -nv --detect-plugins=perfsonar_filesystems HOST           # one service
cmk --debug -nv --detect-plugins=perfsonar_filesystems HOST   # a crashing check: the traceback
```
The plugin names are `perfsonar_` plus `summary`, `http`, `meshes`, `psconfig_agent`, `lookup`, `hardware`, `units`, `filesystems`, `clock` and `pscheduler`.

**Run the pScheduler diags check** (`pscheduler troubleshoot` over the API; it posts a one-second idle test to the host):
```
~/local/lib/python3/cmk_addons/plugins/perfsonar/libexec/check_perfsonar_diags HOST; echo "exit $?"
```
It prints the same lines `pscheduler troubleshoot --host HOST --stats` would print. `--quick` skips the idle test.

**Run the host check:**
```
~/local/lib/python3/cmk_addons/plugins/perfsonar/libexec/check_perfsonar_host ~/lib/nagios/plugins IPV4 IPV6
```
Either address may be `""`.

**What the monitoring holds for a host:** its labels, services, rules that apply and check parameters:
```
cmk -D HOST
```

**Refresh a host's services now:** in the GUI, reschedule the host's **Check_MK** service. That runs the special agent, which feeds every hourly service. The other services can be rescheduled one by one. Don't do it for all hosts at once (see RELEASING.md, Notes).

## Configuration

**Hosts** come from discovery, in the folder `/perfsonar`. Don't add or edit them in the GUI: discovery sets them from the pSConfig meshes and the registries every 6 h, with their labels (`psetf/latency`, `psetf/bandwidth`, `psetf/mesh/<mesh>`, `psetf/ipv4`, `psetf/ipv6`, `psetf/cric`, `psetf/gocdb`, `psetf/osg`). WLCG CRIC is the source of truth: GOCDB and OSG Topology count only for hosts CRIC does not list. `psetf/cric` is `yes` (an active CRIC perfSONAR service), `inactive` (CRIC lists the host only as disabled or deleted; it is monitored because a mesh includes it) `missing` (no CRIC entry, and a WLCG host) or `not-wlcg` (no CRIC entry, not a WLCG host). A host is a WLCG host if it is in a WLCG mesh (`WLCG_MESHES` in `psetf/discovery.py`, or `wlcg_meshes` in the discovery config), registered in GOCDB, or owned by ATLAS, CMS, ALICE or LHCb in OSG Topology. Each host's **perfSONAR registration** service shows the same: OK when active in CRIC or not a WLCG host, WARN otherwise. The discovery log lists the WLCG hosts with no CRIC entry. CRIC's certificate chains to the CERN Root CA: `cric_ca_file` in the discovery config points at it. If CRIC can't be read, discovery uses its last good copy (`state/cric.json`). To see what the next run would change:
```
cd /root/psetf2/discovery && python3 -m psetf.discovery --config /root/psetf2/discovery.json --dry-run
```
It prints the hosts to create, update and delete, and changes nothing. Its log is `/root/psetf2/state/discovery.log`.

**Rules** whose description starts with `psetf:` belong to `psetf/site_setup.py`: the host check, the special agent and its interval, the diags check, PING, owamp, the retry counts and the maddash link. To change one, change `site_setup.py` in a PR. After the merge, copy `psetf/` to `/root/psetf2/discovery/` and run:
```
cd /root/psetf2/discovery && python3 -m psetf.site_setup --config /root/psetf2/discovery.json --dry-run   # what would change
cd /root/psetf2/discovery && python3 -m psetf.site_setup --config /root/psetf2/discovery.json             # apply and activate
```
An edit made in the GUI to a `psetf:` rule is undone the next time site_setup runs. Other rules made in the GUI stay, but they are not in this repository.

**After a change in the GUI,** use **Activate changes** (top right). The checks themselves are in the package; a change to them is a release (RELEASING.md).

**New services** after a release appear with the daily service discovery (04:47), or at once for one host:
```
cmk -I HOST && cmk -O
```

## Exporter (analytics)

Every 5 minutes the site's cron runs the exporter. It sends the `meta` and `status` documents to `ps-collection.atlas-ml.org`, which fills `ps_meta` and `ps_status`.

- **Is it sending?** `tail var/log/psetf-exporter.log` shows a line per run, for example `sent 12 documents (0 meta, 12 status)`. A traceback means the run failed, and the next run tries again. Each host's toolkit summary is kept until it is sent. A host's status is only its latest pScheduler result, so a long outage leaves a gap in `ps_status`.
- **"redirects to …" in the log:** the collector moved, for example from http to https. Put the new address in `ls_uri` in `etc/psetf/exporter.json`. The exporter does not follow redirects, because requests resends a redirected PUT without its body and the collector then answers 500.
- **What would it send?** `python3 -m cmk_addons.plugins.perfsonar.lib.exporter --dry-run | head`. It prints the documents and changes nothing.
- **Configuration:** `etc/psetf/exporter.json`. Mode `send` on the production psetf only. `ls_uri` defaults to `https://ps-collection.atlas-ml.org`.
- **Don't run it by hand with `--mode file` on the production psetf.** That marks the documents as delivered, but writes them to a file, so the collector never gets them. Use `--dry-run`.

The `meta` documents come from the agent's copies of each host's toolkit summary, in `var/psetf/summaries/HOST.json`. Each host's is sent once a day.

## Logs and files

| What | Where (in the site, unless a path is absolute) |
|---|---|
| Monitoring core (state changes, alerts) | `var/log/nagios.log`, older days in `var/nagios/archive/` |
| Web interface | `var/log/web.log` |
| Notifications (no notifications are sent today: no contact has an email address) | `var/log/notify.log` |
| Exporter | `var/log/psetf-exporter.log`, state in `var/psetf/exporter-state.json` |
| Discovery | `/root/psetf2/state/discovery.log` on the host |
| Toolkit summaries | `var/psetf/summaries/` |
| Graphs | `var/pnp4nagios/perfdata/HOST/` |

The state changes of one service, for example:
```
printf 'GET log\nColumns: time state state_type plugin_output\nFilter: host_name = HOST\nFilter: service_description = PING IPv6\nLimit: 20\n' | lq
```
