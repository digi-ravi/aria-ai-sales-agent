# Open Issues

Known limitations in Aria that are not bugs in the "something crashed" sense — the code does
exactly what it was written to do. They are listed here because each one can quietly make Aria
answer worse without anything failing loudly.

Status key: **Open** = confirmed, no fix in place. **Fixed** = resolved in code and verified locally; the entry stays for the history and for anything still worth watching.

---

## 1. Knowledge sync only reads a fixed list of pages

**Status:** Fixed 2026-09-03 — verified locally, not yet verified on the server
**Where:** [aria_knowledge_sync.py](aria_knowledge_sync.py) (`discover_urls`, `SITEMAP_URLS`,
`check_expected_pages`)

The crawler used to walk a hardcoded list of ~23 site paths, following no links and discovering
nothing on its own. Publishing a page meant editing Python by hand, and forgetting to was silent.

**What changed.** Pages are now read from the site's Yoast sitemap (`/sitemap_index.xml`) on every
run. Local result: **95 pages crawled instead of 23**, `company.json` 63KB → 236KB, all 23
previously-configured paths still present.

`PAGES_TO_CRAWL` was kept, repurposed as a safety net with two jobs:

1. **Fallback** — if no sitemap resolves, the crawler uses the list rather than returning nothing,
   so an SEO plugin change cannot leave Aria with no knowledge at all.
2. **Expected-page check** — `check_expected_pages()` verifies every path on the list turned up in
   discovery, and the sync log records `missing_expected`.

The sync log now carries `discovery_source` (`sitemap` or `fallback-list`) so it is visible which
path ran. **`fallback-list` is an alert, not a detail** — it means Aria is running on 23 pages.

Archive sitemaps (`category`, `post_tag`, `author`) and boilerplate URLs (`sample-page`,
`privacy-policy`, cart/checkout) are excluded — they carry links, not facts, and dilute retrieval
scoring. `MAX_PAGES = 150` caps a runaway sitemap.

**Still worth watching.**

- **Retrieval quality.** The knowledge base nearly quadrupled. Retrieval still passes only the top
  3 sections, but scoring now spans 95 pages, so blog posts compete with service pages on token
  overlap. Spot-check real questions after deploying — this is the one that could quietly make
  answers worse.
- **Sync duration** went from ~10s to ~45s.
- **Three dead URLs** (`/testimonial/ubsdigiCloud-*`) 404 on every run. They come from the site's
  own sitemap, not the crawler. `status` stays `success` — the threshold only flags `partial` when
  failures exceed 5 pages or 15%, so a few stale links do not mask a real problem.
- **`/digisfa/`, `/digifield360/`, `/digienqash/`** no longer need uncommenting; they will be
  discovered automatically once published.

---

## 2. Product information lives in code, not on the website

**Status:** Open (deliberate — documented so it is not mistaken for a bug)
**Where:** [aria_knowledge_sync.py:92](aria_knowledge_sync.py#L92) (`PRODUCT_KNOWLEDGE`), merged into
the output as `own_products` at [aria_knowledge_sync.py:250](aria_knowledge_sync.py#L250)

Pricing, features, and results for digiSFA, digiEnqash, and digiField360 are typed by hand into a
Python dict in the sync service.

**Why it is this way.** Those product pages are not public yet. Keeping the facts in code means
they survive in Aria's knowledge base regardless of what is on the website — `own_products` is
always included, crawl or no crawl.

**Impact.** To change product pricing you edit source code and redeploy the sync service; the
website is not the source of truth for these three products. Anyone who updates pricing on a
future website page without also updating this dict will end up with two disagreeing answers.

**Possible directions.** Once the product pages are live, either move the facts to the pages and
delete the dict, or keep the dict as the authority and have the pages generated from it — but not
both independently.

---

## 3. Every sync replaces `company.json` completely

**Status:** Open
**Where:** [aria_knowledge_sync.py:270](aria_knowledge_sync.py#L270) (`save_knowledge`), called from
[aria_knowledge_sync.py:294](aria_knowledge_sync.py#L294) (`run_full_sync`)

The sync rebuilds the knowledge file from scratch on every run. It does not merge, patch, or
reconcile against the previous version.

Two consequences:

**a) Never hand-edit `knowledge/company.json`.** Any manual edit is destroyed on the next sync —
nightly at 02:00 UTC at the latest. The same applies to `knowledge/sync_log.json`. Changes belong
in `PRODUCT_KNOWLEDGE` or on the website.

**b) A partial crawl silently degrades the knowledge base.** `build_knowledge_json()` keeps only
pages that came back successfully, and `save_knowledge()` writes the result unconditionally —
there is no minimum-page floor, no comparison against the previous file, and no backup of it. If
the website is down, slow, or rate-limiting when the nightly job fires, Aria ends up with a
thinner knowledge base and stays that way until the next successful run, up to 24 hours later.
The failure count is recorded in `_meta` and the sync log, but nothing acts on it or alerts on it.

**Possible directions.** Refuse to overwrite when the crawl succeeds on fewer than some threshold
of pages (or notably fewer than the last good run); keep the previous `company.json` as a fallback
and restore it on a bad run; alert on a non-zero `pages_failed`.

---

# Suggestions & Improvements

Not defects — architecture and operations changes that would reduce the number of things that can
go wrong. Recorded here so the reasoning survives; none of this is implemented yet.

## 4. The two services do not need to be two processes

**Status:** Proposal
**Where:** `app` in [aria_whatsapp_backend.py](aria_whatsapp_backend.py) and
[aria_knowledge_sync.py](aria_knowledge_sync.py)

They are two ports today for one reason: two FastAPI `app` objects, so two processes, so two ports.
There is no architectural need behind it.

The telling detail is that **they never call each other.** The only thing they share is
`knowledge/company.json` on disk. That is unusually loose coupling — and it means the split buys
almost nothing.

Splitting services pays off when you need to scale them independently (ten chat servers, one
crawler), isolate crashes, or deploy them separately. Here: chat is tiny, the crawler runs once a
night, both live on one box, and both deploy together. The cost of separation is being paid without
any of the benefit being collected.

### Option A — Keep two processes (current)

Two systemd services, two ports. More moving parts: two things to start, monitor, and remember to
restart.

### Option B — Merge into one app

Mount the sync app inside the chat app. One process, one port:

```python
from aria_knowledge_sync import app as sync_app
app.mount("/sync-service", sync_app)
```

One process to run, the scheduler still fires, everything on port 8000. Minimal change — about five
minutes of work.

### Option C — Drop the web service entirely; use cron ⭐ recommended

The sharper question is why the crawler is a web server at all. It exists to serve
`/sync/manual`, `/sync/status`, `/knowledge/preview`, `/health` and `/wp-hook` — and of those, the
only one genuinely needed is the WordPress webhook. A nightly sync does not need HTTP; it is a
scheduled script.

```cron
# 2 AM daily
0 2 * * * cd /home/ubuntu/aria-project && venv/bin/python -c "import asyncio, aria_knowledge_sync as s; asyncio.run(s.run_full_sync('cron'))"
```

No second service, no second port, no APScheduler, nothing to crash at 3 AM.

**Recommendation: Option C, plus move the `/wp-hook` endpoint into the chat backend** so WordPress
still triggers instant updates. Result: one process, one port, one systemd service, plus a cron
line — genuinely less to go wrong than today, and one long-running process removed from the server.

**Worth checking first:** the sync service does not appear to be running in production at all.
Nginx proxies only `/api/` to port 8000 ([DEPLOYMENT.md](DEPLOYMENT.md)), and port 8001 appears
nowhere in the deployment. If that is right, the nightly sync is not currently happening on the
server, which makes Option C a fix rather than a refactor.

---

## 5. Nothing survives a reboot, and there are no logs

**Status:** Open — highest priority
**Where:** production only; also recorded under "Known issues" in [DEPLOYMENT.md](DEPLOYMENT.md)

These matter more than the port count, and both are fixed by the same change.

**a) Nothing survives a reboot.** The chat backend runs as a loose background process. Reboot the
EC2 box and Aria is down until someone SSHes in and starts it by hand. This is the single biggest
operational risk right now — bigger than the sync question above.

**b) There are no logs.** When Gemini fails there is nowhere to look. This is not hypothetical: the
AI provider is currently failing in production (see "Known issues" in
[DEPLOYMENT.md](DEPLOYMENT.md)), and the missing log is exactly what is blocking the diagnosis.

**Fix for both:** make the chat backend a systemd service. Reboot-safe, and `journalctl -u aria`
gives proper logs for free.

### Suggested order

1. **Chat backend → systemd.** Fixes reboot survival and logging, and surfaces the actual Gemini
   error that is currently invisible.
2. **Sync → cron** (Option C above).

That is the cleaner setup, and step 1 unblocks the outstanding production bug.
