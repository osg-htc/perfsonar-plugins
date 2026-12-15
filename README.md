# perfsonar-plugins: psetf

psetf monitors the WLCG/OSG perfSONAR hosts at https://psetf.aglt2.org/psetf/. It runs on CheckMK 2.5 Community, from this repository:

- **`cmk_addons/plugins/perfsonar`:** the CheckMK extension package `psetf_perfsonar`, with the special agent, the checks, the pScheduler diags check and the analytics exporter;
- **`psetf/`:** host discovery (pSConfig meshes; WLCG CRIC, with GOCDB and OSG Topology as fallback) and the site rules;
- **`deploy/`:** `install-site.sh`, which installs the package into a site, and in `deploy/psetf/` copies of the files that run psetf on its host;
- **`packaging/`:** builds the package (`.mkp`);
- **`tests/`:** run with `python3 -m pytest -q tests`.

More documentation:

- [OPERATIONS.md](OPERATIONS.md): day-to-day work on psetf, such as checking one host by hand, applying configuration and checking the exporter;
- [RELEASING.md](RELEASING.md): releases, deployment, and what runs where on psetf;
- [deploy/psetf/README.md](deploy/psetf/README.md): the host files, and rebuilding psetf from scratch.

## Services

Each host gets these services. Their names are those of the former ETF checks, so history and graphs carried over.

**Hourly, from one special agent run per host.** The agent reads the toolkit summary (or the OSG testpoint's `/osg/testpoint.json`), the pScheduler API, and the perfSONAR 5.1+ Prometheus exporters (`perfsonar_host_exporter`, `node_exporter`):

| Service | Checks |
|---|---|
| perfSONAR json summary | the toolkit summary answers; versions |
| perfSONAR services: http/https | the toolkit web services |
| perfSONAR services: pscheduler | pScheduler statistics: runs pending, failed, missed and so on |
| perfSONAR configuration: meshes | the host's pSConfig remotes; it should have a central mesh configuration. A host subscribed under another of its DNS names (a CNAME's target, its reverse name) WARNs when that auto-URL has no tasks but its own has: the meshes list it by its own name, so it runs no tests of its own |
| perfSONAR configuration: pSConfig agent | the agent runs and fetches its configuration |
| perfSONAR registration: Lookup Service | informational: whether the host is registered in the Lookup Service |
| perfSONAR hardware check | CPU, memory, NIC speed and MTU |
| perfSONAR services: systemd units | perfSONAR units failed, missing or stopped |
| perfSONAR host: filesystems | free space, one row per filesystem |
| perfSONAR host: clock | NTP synchronisation and offset |

Where a site's exporters refuse psetf (HTTP 403), the services that need them WARN and say how to allow access.

**Daily:** **perfSONAR services: pscheduler diags** is `pscheduler troubleshoot --host HOST --stats` over the pScheduler REST API. It includes an idle test that must run and be archived. Its details are the lines troubleshoot prints.

**Every minute,** changing state after 3 failures in a row: **PING**, **PING IPv6**, **perfSONAR services: owamp** (and owamp IPv6, latency hosts), **perfSONAR services: web/https IPv6**.

**The host check** is TCP 443, over IPv4 or, failing that, IPv6.

## History

Until 28 Nov 2026, psetf was ETF on CheckMK 2.3: the cmk-etf image with `check_ps`, an ncgx discovery plugin, and n-stream for the analytics. Its sources were removed from this repository on 30 Nov 2026; tag 1.4.6 still has them. The ETF images (`ghcr.io/osg-htc/perfsonar-plugins:X.Y.Z`, last 1.4.6) remain in the registry.
