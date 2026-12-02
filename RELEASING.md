# Releasing perfsonar-plugins

psetf monitors the WLCG/OSG perfSONAR hosts. Since 28 Nov 2026 it runs on CheckMK 2.5 Community at https://psetf.aglt2.org/psetf/. This repository holds:

- **`cmk_addons/plugins/perfsonar`:** the CheckMK extension package `psetf_perfsonar`, with the special agent, the checks, the pScheduler diags active check and the analytics exporter;
- **`psetf/`:** host discovery and the site rules. Both run on the container host and use the site's REST API;
- **`deploy/install-site.sh`:** installs the package into the site, along with the site settings a package cannot carry.

Day-to-day work on psetf (checking one host, applying configuration, the exporter) is in [OPERATIONS.md](OPERATIONS.md).

## Versions

Releases are numbered `X.Y.Z`. Each GitHub release carries `psetf_perfsonar-X.Y.Z.mkp`.

- **Z:** fixes.
- **Y:** new checks or behaviour.
- **X:** changes that need action when deploying, such as a CheckMK minor upgrade, a site migration or new required configuration.

A release is never rebuilt or overwritten. A fix is a new release.

## What is pinned

- **CheckMK:** the image tag in `/root/psetf2/docker-compose.yml` on psetf, `docker.io/checkmk/check-mk-community:2.5.0p21` today. `packaging/build-mkp.sh` builds the package with its own copy of that tag (`IMAGE`); change both together.
- **The package's dependencies:** none beyond what the CheckMK image ships (Python 3, `requests`).

Change a pin in a PR, then release.

## Cutting a release

1. Merge the changes to `main`. **Checks** and **MKP** run on every PR.
2. Create the release, which also creates the tag:
   ```
   gh release create X.Y.Z --repo osg-htc/perfsonar-plugins --target main --generate-notes
   ```
   You can also use the GitHub web page: Releases, then "Draft a new release", with a new tag `X.Y.Z`.
3. The tag starts the **MKP** workflow, which attaches `psetf_perfsonar-X.Y.Z.mkp` to the release. Wait for it to finish (`gh run watch`).

To build a package locally, run `packaging/build-mkp.sh X.Y.Z`. It needs podman or docker.

## psetf: what runs where

On psetf (`ssh root@psetf`):

| What | Where |
|---|---|
| CheckMK site `psetf` (container `psetf2_checkmk`, on 127.0.0.1:5010) | compose project `psetf2`, `/root/psetf2/docker-compose.yml`. The `cmkadmin` password is in `/root/psetf2/.env` (root only) |
| The site itself, including graphs and the exporter's state | podman volume `psetf2_psetf2-sites` |
| Login (container `psetf2_front`, on 127.0.0.1:5011): Apache with mod_auth_openidc, CILogon | `/root/psetf2/front`: `Containerfile`, `psetf-front.conf` with the allowed users, and `secret/oidc-secret.conf`, which holds the client secret and must never go into a repository |
| TLS for psetf.aglt2.org (container `caddy`) | `/opt/caddy/etc/Caddyfile` |
| Discovery, every 6 h, plus `--rediscover` daily at 04:47 | `/etc/cron.d/psetf2-discovery`. It runs the `psetf/` package from `/root/psetf2/discovery`, with `/root/psetf2/discovery.json`, as the automation user `psetf-discovery` (secret in `/root/psetf2/discovery.secret`), and logs to `/root/psetf2/state/discovery.log` |
| Analytics exporter, every 5 minutes (site cron) | configuration in the site's `etc/psetf/exporter.json`, mode `send`; log in `var/log/psetf-exporter.log` |
| Release files | `/root/psetf2/release-X.Y.Z` |

The flow of a request: caddy (TLS, and it drops any client-sent `X-Remote-User`) → `psetf2_front` (CILogon; any institutional login, i.e. one with an eppn, is admitted; it sets `X-Remote-User` to the eppn for the named admins and to the read-only `psetf-guest` for everyone else) → the site, which trusts that header (`auth_by_http_header`). mod_auth_openidc returns HTTP 500 to any request whose host name is not psetf.aglt2.org, so caddy redirects the other names there.

Both containers have `restart: always`, and `podman-restart.service` is enabled, so they come back after a reboot.

### Who can log in

Anyone with an institutional login (InCommon or eduGAIN, through CILogon) can view psetf, as the shared read-only CheckMK user `psetf-guest`; nothing needs adding for them. Their real eppn is in the `psetf2_front` access log (`podman logs psetf2_front`). CILogon's social logins (Google, GitHub, ORCID, Microsoft) carry no eppn and get HTTP 401.

To give someone their own account (for example an admin):

1. Add the eppn to both `RequestHeader set X-Remote-User` lines in `/root/psetf2/front/psetf-front.conf`.
2. Rebuild and recreate the front. The configuration is copied into the image:
   ```
   podman build -t localhost/psetf-front:2 /root/psetf2/front
   cd /root/psetf2 && podman-compose up -d --no-deps front
   ```
3. In CheckMK, create the user with the eppn as its name and the role it needs. Do this before step 2: CheckMK 2.5 accepts any name in the header, and an unknown name gets an empty session with no permissions.

## Deploying a release on psetf

1. **Fetch the release** on a machine with `gh` and a clone of this repository, then copy it to psetf:
   ```
   mkdir release-X.Y.Z
   gh release download X.Y.Z --repo osg-htc/perfsonar-plugins -p '*.mkp' -D release-X.Y.Z
   git archive X.Y.Z deploy psetf | tar -x -C release-X.Y.Z
   scp -r release-X.Y.Z root@psetf:/root/psetf2/
   ```
2. **Install it just after an exporter run,** at about 30 s past a minute divisible by 5. The install restarts the core, and the Livestatus socket is briefly missing; an exporter run at that moment fails with a traceback. Nothing is lost, since the next run sends everything, but the log looks alarming.
   ```
   cd /root/psetf2/release-X.Y.Z
   bash deploy/install-site.sh psetf2_checkmk psetf psetf_perfsonar-X.Y.Z.mkp
   ```
3. **If `psetf/` changed,** replace the discovery copy, and apply the rules if they changed:
   ```
   rm -rf /root/psetf2/discovery/psetf && cp -a /root/psetf2/release-X.Y.Z/psetf /root/psetf2/discovery/
   cd /root/psetf2/discovery && python3 -m psetf.site_setup --config /root/psetf2/discovery.json
   ```
4. **If the release adds or changes services,** run a service discovery (`cmk -I`, as the site user) in small batches of hosts, or wait for the daily `--rediscover`. See "Don't force..." below.
5. **Check:**
   - `podman exec psetf2_checkmk omd status psetf` says everything is running;
   - `podman exec psetf2_checkmk su - psetf -c 'mkp list'` shows the new version enabled and the previous one disabled;
   - the next exporter run logs `sent N documents` in `var/log/psetf-exporter.log`;
   - https://psetf.aglt2.org/psetf/ redirects to CILogon.
6. **To roll back,** run `install-site.sh` with the previous MKP. It disables the other version and enables that one.
7. **After a few quiet days,** remove the older package: `mkp remove psetf_perfsonar <old version>`, as the site user.

### What install-site.sh does

It installs the package, and sets the site-level pieces an MKP cannot carry:

- cron's PAM setting in the container (`pam_loginuid` optional), without which cron runs none of the site's jobs;
- the exporter cron file;
- `etc/psetf/exporter.json`, mode `file` unless already configured;
- Nagios `service_check_timeout` of 300 s, for the 240 s diags check;
- Nagios `max_service_check_spread` of 30 minutes (CheckMK's default is 5), so a site without a saved schedule does not start every special agent at once;
- an RRD heartbeat of 36 h for the daily diags check's graphs (pnp4nagios `check_commands/check_mk_active-perfsonar_diags.cfg`; existing graph files are tuned), without which its graphs stay empty;
- reloads of Apache and the core.

It is idempotent: the same version is left alone, and any other enabled version is disabled.

**Run it again after recreating the container,** for example for a CheckMK upgrade, even with the same version: the PAM setting lives in the container, not in the site volume.

### Notes

**The container needs** `cap_add: [NET_RAW]` (for `check_icmp`) and a process limit above podman's default of 2048, for example `pids_limit: 8192`. Each special agent run takes about 8 processes and threads. With 258 hosts running at once, the site ran out on 27 Nov 2026 (`can't start new thread`). An existing container can be changed without a recreate: `podman update --pids-limit 8192 CONTAINER`.

**Don't force the special agent or the diags check on all hosts at once** (for example to test a release): the runs stay in step after that, every hour for the agent and every day for diags. Force them in small batches, or reschedule them across the interval: the hour for the agent, the day for diags. 258 diags checks running in step left 20 hosts without an idle test result on 28 Nov 2026.

**The exporter sends to the analytics collector only in mode `send`,** and only the production psetf may use it. A test site stays on `file`, or the analytics get every document twice.

## The retired ETF psetf

The ETF psetf's containers are still on psetf, stopped, with restart policy `no`: `etf_ps`, `logstash_meta` and `logstash_status`, from `/root/docker-compose.yml`. They are kept for rollback only. **Never start them while the exporter is in mode `send`:** n-stream would send the same analytics documents a second time. Their image, `ghcr.io/osg-htc/perfsonar-plugins:1.1.1`, is on the host and in the registry; the last one built is 1.4.6. The ETF sources were removed from this repository on 30 Nov 2026: tag 1.4.6 has them, and the old deployment procedure is in this file's history.
