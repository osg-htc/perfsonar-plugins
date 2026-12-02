# psetf host files

These are copies of the files that run psetf on psetf.aglt2.org, so the deployment can be rebuilt from this repository. The host has the real ones. To change one, change it here in a PR, then copy it to the host. RELEASING.md describes how the pieces fit together.

| File here | On psetf | Notes |
|---|---|---|
| `docker-compose.yml` | `/root/psetf2/docker-compose.yml` | compose project `psetf2`: the CheckMK site and the front. Needs `/root/psetf2/.env` with `CMK_PASSWORD=` (cmkadmin; root only) and the network `psetf2net`, created once with the command in the file |
| `front/Containerfile` | `/root/psetf2/front/Containerfile` | the front image, `localhost/psetf-front:2` |
| `front/psetf-front.conf.example` | `/root/psetf2/front/psetf-front.conf` | Apache and mod_auth_openidc. Fill in the CILogon client ID and the admin eppns (in both `RequestHeader` lines). The image copies this file in, so rebuild it after a change |
| `front/oidc-secret.conf.example` | `/root/psetf2/front/secret/oidc-secret.conf` | the client secret and the cookie passphrase. Root only (0600), and never committed |
| `Caddyfile` | `/opt/caddy/etc/Caddyfile` | TLS, and the routes to the front. The `caddy` container is not part of this compose project |
| `psetf2-discovery.cron` | `/etc/cron.d/psetf2-discovery` | discovery every 6 h, and a full service discovery daily |
| `discovery.json` | `/root/psetf2/discovery.json` | discovery and site_setup configuration. `api_secret_file` points to the automation user's secret, `/root/psetf2/discovery.secret` (root only) |

## Settings that live in the site

These are not in any file here:

- **`auth_by_http_header = 'X-Remote-User'`,** appended to the site's `etc/check_mk/multisite.d/wato/global.mk`. It makes CheckMK trust the user name the front sets. Without it, users get CheckMK's own login page.
- **The CheckMK users:** one per admin eppn, named by the eppn, with the `admin` role, plus `psetf-guest` with the `guest` role. Every institutional login that is not an admin is mapped to `psetf-guest`, so viewers need no account of their own.
- **The automation user `psetf-discovery`,** whose secret goes in `/root/psetf2/discovery.secret`.
- **What `deploy/install-site.sh` and `python3 -m psetf.site_setup` set up.**

## Rebuilding from scratch

1. Create the network (command in `docker-compose.yml`), `/root/psetf2/.env` and `/root/psetf2/front/secret/oidc-secret.conf`.
2. Copy the files above into place, and fill in `psetf-front.conf`.
3. Build the front: `podman build -t localhost/psetf-front:2 /root/psetf2/front`.
4. Start: `cd /root/psetf2 && podman-compose up -d`.
5. Set `auth_by_http_header` in the site, create the admin users, `psetf-guest` (role `guest`) and the automation user.
6. Install the latest release as in RELEASING.md: `install-site.sh`, then `site_setup`, then discovery.
7. Set the exporter to `send` in the site's `etc/psetf/exporter.json`, but only on the production psetf.
8. Make sure `podman-restart.service` is enabled, so the containers start at boot.
