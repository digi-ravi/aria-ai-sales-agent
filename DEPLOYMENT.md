# Deployment

How Aria runs in production. Server config lives only on the EC2 box, so this file
is the written record of it.

Last updated: 2026-09-03

## Live URLs

| What | URL |
|---|---|
| Chat page | https://aria.digicloudsolns.com |
| Chat API | https://aria.digicloudsolns.com/api/v1/chat |

`http://` redirects to `https://` automatically (301).

## Server

AWS EC2, Ubuntu, region ap-south-1 (Mumbai). SSH as user `ubuntu`.

SSH access is restricted by IP in the security group — if you connect from a new
network, add your IP to the inbound SSH rule first or you will time out.

| | |
|---|---|
| Public IP | Elastic IP (static — survives stop/start) |
| Internal hostname | `ip-172-31-11-128` |

### Where things live

| Path | What |
|---|---|
| `/home/ubuntu/aria-project/` | Python app + `.env` |
| `/var/www/aria/aria-chat-page.html` | The chat page Nginx serves |
| `/etc/nginx/sites-available/aria` | Nginx config (symlinked into `sites-enabled/`) |
| `/etc/letsencrypt/live/aria.digicloudsolns.com/` | SSL certificate |

The Python app deliberately sits **outside** `/var/www`. `.env` holds API keys and the
WhatsApp token; anything under `/var/www` risks being served as a static file, so keeping
the app out of there means a stray config rule can't expose the secrets.

`/var/www/aria/` is **not** a git checkout — the HTML was copied there manually. Editing
the repo does not update the live page. See "Deploying a change" below.

## Request flow

```
browser ──https──> Nginx :443 ──┬── /api/  ──proxy──> uvicorn 127.0.0.1:8000  (Python app)
                                │
                                └── /      ──file───> /var/www/aria/aria-chat-page.html
```

Port 8000 is not open to the internet — Nginx is the only way in. That is intentional:
it terminates SSL and keeps the app process off the public network.

The page calls the API as a **relative path** (`fetch("/api/v1/chat")`), not a full URL.
This matters:

- it works on http and https without edits, avoiding mixed-content blocking
- it survives a domain change
- page and API share an origin, so CORS never comes into play

Do not put a hardcoded domain or IP back into that fetch call.

## DNS

Managed at **GoDaddy** (nameservers `ns29/ns30.domaincontrol.com`).

| Type | Name | Value |
|---|---|---|
| A | `aria` | the Elastic IP |

The `@` record points at the main website on a **different** server — leave it alone.

Name is `aria`, not `aria.digicloudsolns.com`; GoDaddy appends the domain itself.

## Security group (inbound)

| Port | Source | Why |
|---|---|---|
| 22 | single IP | SSH |
| 80 | 0.0.0.0/0 | HTTP, and Let's Encrypt renewal checks |
| 443 | 0.0.0.0/0 | HTTPS |

Port 80 must stay open even though everything redirects to HTTPS — certificate renewal
verifies over port 80 and will fail silently if it is closed.

## SSL

Let's Encrypt via Certbot, installed with the `--nginx` plugin. Auto-renews via a
scheduled task; first certificate expires 2026-12-02.

Certbot matches a certificate to a site by its `server_name`. The config originally had
`server_name _;` (match-any), so `certbot --nginx` obtained the certificate but failed to
install it with *"Could not automatically find a matching server block"*. Fixed by setting
the real hostname:

```nginx
server_name aria.digicloudsolns.com;
```

then re-running `sudo certbot install --cert-name aria.digicloudsolns.com`.

If the domain ever changes, update `server_name` **before** running Certbot.

Check renewal without waiting for expiry:

```bash
sudo certbot renew --dry-run
```

## Deploying a change

### The HTML page

`/var/www/aria/` is not a repo, so a `git pull` will not update it. Copy the file in:

```bash
sudo cp /var/www/aria/aria-chat-page.html /var/www/aria/aria-chat-page.html.bak
sudo cp ~/aria-project/aria-chat-page.html /var/www/aria/aria-chat-page.html
```

No Nginx reload needed — it reads the file per request. Hard-refresh the browser
(`Ctrl+Shift+R`) or you will keep seeing the cached old page.

### Nginx config

```bash
sudo nano /etc/nginx/sites-available/aria
sudo nginx -t && sudo systemctl reload nginx
```

Always `nginx -t` first. If it fails the reload is skipped and the site stays up.

## Checks

```bash
# on the server
curl -s http://127.0.0.1:8000/health          # app alive?
sudo ss -tlnp | grep -E ':80|:443'            # Nginx on both ports?

# from anywhere
curl -I https://aria.digicloudsolns.com/      # page + valid cert
curl -X POST https://aria.digicloudsolns.com/api/v1/chat \
  -H "Content-Type: application/json" \
  -d '{"session_id":"test","message":"hi","history":[]}'
```

`/health` through the public URL returns the **HTML page**, not JSON — there is no proxy
rule for that path, only `/api/`. Not a fault. Use `127.0.0.1:8000/health` on the server
to health-check the app.

## Known issues

**AI provider is failing.** The API returns 200 with the fallback text *"I'm sorry, I'm
having trouble generating a response right now."* — Aria's graceful catch in
`get_gemini_reply()` when the Gemini call raises. Calls take up to ~37s before failing,
which points at a network timeout or bad credential rather than an instant rejection.
Predates the domain migration and is unrelated to it. To diagnose, check the app log for
the `Gemini API error` entry and confirm `GEMINI_API_KEY` is set in the server's `.env`.

**CORS is wide open.** `allow_origins=["*"]` in `aria_whatsapp_backend.py` lets any site
call the API. Harmless while the widget shares an origin with the API, but lock it to the
real site origin before embedding on the main website.

**No process manager.** The app runs as a loose background process, so it will not come
back after a reboot. Worth a systemd unit — that also gives proper logs via
`journalctl -u aria`, instead of hunting for a log file.
