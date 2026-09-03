"""
Aria Auto-Knowledge Sync System
================================
Keeps Aria's knowledge base automatically up to date when:
  A) Your website content changes (crawler — runs nightly)
  B) You publish/update a WordPress page (webhook — fires instantly)

WHAT THIS SOLVES:
  Without this: developer manually edits knowledge.json + redeploys every time
  With this:    Aria updates automatically, zero developer involvement

ARCHITECTURE:
  WordPress site
      │
      ├── On publish/update → WordPress webhook → POST /wp-hook → sync runs instantly
      │
      └── Nightly at 2 AM  → scheduled job     → crawl + sync runs automatically

  Both paths end at the same place:
      crawl pages → extract clean text → rebuild knowledge.json → hot-reload Aria

SETUP (one-time, by developer):
  1. pip install fastapi uvicorn httpx beautifulsoup4 openai apscheduler python-dotenv
  2. cp .env.example .env  (fill in your values)
  3. Install the WordPress plugin snippet (see bottom of file) on digicloudsolns.com
  4. uvicorn aria_knowledge_sync:app --host 0.0.0.0 --port 8001 --reload
  5. That's it — Aria now self-updates.

FILES PRODUCED:
  knowledge/company.json     → rebuilt from live website on every sync
  knowledge/sync_log.json    → timestamp + pages crawled + any errors
"""

import os, json, hashlib, asyncio, logging
from datetime import datetime
from pathlib import Path
from typing import Optional

import warnings

import httpx
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

# Sitemaps are XML but we parse them with html.parser on purpose — it avoids
# an lxml dependency and works fine for extracting <loc> tags.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("aria-sync")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ── Config ────────────────────────────────────────────────────────────────────
SITE_URL           = os.getenv("SITE_URL", "https://www.digicloudsolns.com")
WP_WEBHOOK_SECRET  = os.getenv("WP_WEBHOOK_SECRET", "your-secret-here")
OPENAI_API_KEY     = os.getenv("OPENAI_API_KEY", "")
KNOWLEDGE_DIR      = Path(os.getenv("KNOWLEDGE_DIR", "./knowledge"))
KNOWLEDGE_FILE     = KNOWLEDGE_DIR / "company.json"
SYNC_LOG_FILE      = KNOWLEDGE_DIR / "sync_log.json"

KNOWLEDGE_DIR.mkdir(parents=True, exist_ok=True)

# Pages are discovered automatically from the site's sitemap (see discover_urls).
# This list is no longer the source of truth for what gets crawled — it is a
# safety net with two jobs:
#   1. Fallback if discovery fails (sitemap moved/removed by a plugin change),
#      so Aria never loses its knowledge because of an SEO plugin update.
#   2. Expected-page check — if discovery misses one of these, the sync log says
#      so instead of quietly shipping a thinner knowledge base.
PAGES_TO_CRAWL = [
    "/",                                          # Home
    "/salesforce-partner/",                       # About / Company
    "/expertise/",                                # Expertise overview
    "/salesforce-suite/",                         # Agentforce + Salesforce clouds
    "/financial-services/",                       # Industry: Financial Services
    "/salesforce-manufacturing-cloud/",           # Industry: Manufacturing
    "/salesforce-automotive-cloud/",              # Industry: Automotive
    "/salesforce-consumer-goods-cloud/",          # Industry: Consumer Goods
    "/salesforce-health-cloud/",                  # Industry: Healthcare
    "/salesforce-for-real-estate/",               # Industry: Real Estate
    "/salesforce-for-travel-hospitality/",        # Industry: Travel
    "/salesforce-for-logistics-transportation/",  # Industry: Logistics
    "/service/salesforce-solutions/",             # Service: Solutions
    "/service/salesforce-services/",              # Service: Services
    "/service/salesforce-partnership/",           # Service: Partnership
    "/service/salesforce-accelerators/",          # Service: Accelerators
    "/service/salesforce-consultants/",           # Service: Consultants
    "/service/salesforce-implementation/",        # Service: Implementation
    "/service/salesforce-integration/",           # Service: Integration
    "/service/salesforce-practices/",             # Service: Practices
    "/insights/",                                 # Blog / Insights
    "/careers/",                                  # Careers
    "/contact-us/",                               # Contact
    # ── Add new product pages here as you build them: ──────────────────
    # "/digisfa/",                                # (once live on website)
    # "/digifield360/",                           # (once live on website)
    # "/digienqash/",                             # (once live on website)
]

# ── Auto-discovery settings ───────────────────────────────────────────────────
# Yoast/WordPress publishes a sitemap index listing every child sitemap.
SITEMAP_URLS = [
    "/sitemap_index.xml",   # Yoast SEO (what digicloudsolns.com uses)
    "/sitemap.xml",         # generic / other plugins
    "/wp-sitemap.xml",      # WordPress core 5.5+
]

# Child sitemaps to ignore. These are archive/listing pages — they hold links,
# not facts, so crawling them adds noise to retrieval without adding knowledge.
SKIP_SITEMAPS = ("category", "post_tag", "author", "team-category",
                 "service-category", "testimonial-category", "portfolios-category")

# URL patterns to skip regardless of which sitemap they came from.
SKIP_URL_PATTERNS = ("/wp-content/", "/wp-json/", "/feed/", "/tag/",
                     "/author/", "/page/", "?", "#",
                     # WordPress boilerplate / legal pages — no sales value,
                     # and they dilute retrieval scoring if indexed.
                     "/sample-page", "/privacy-policy", "/terms",
                     "/cart", "/checkout", "/my-account")

MAX_PAGES = 150  # ceiling, so a runaway sitemap can't crawl for hours

# Filled in by crawl_website() so save_knowledge() can record how the page list
# was obtained and whether any expected page went missing.
LAST_CRAWL_INFO: dict = {"discovery_source": "unknown", "missing_expected": []}


# digiCloud product knowledge — kept separately so product content
# is preserved even if not yet published on the public website
PRODUCT_KNOWLEDGE = {
    "digiSFA": {
        "status": "LIVE — generally available",
        "full_name": "digiSFA — Field Sales Automation",
        "description": "AI-powered field sales automation for FMCG, pharma, and consumer goods with field reps in India and Southeast Asia. Replaces spreadsheets and disconnected tools.",
        "features": ["GuruAI AI coach per rep via WhatsApp (morning brief, mid-day nudge, evening debrief)", "8 Autonomous Agents (beat planning, collection recovery, territory health, order follow-up, market expansion, supply chain signal, target setting, conversational analytics)", "digiEnqash WhatsApp ordering for retailers 24/7", "Offline-first Flutter mobile app for Tier 2/3 towns", "Perfect Store Score from AI photo analysis (Google Vision)", "9 scheme types calculated on device", "Voice order booking in Hindi + 9 Indian languages via Bhashini"],
        "editions": {"salesforce": "~Rs 1,400-1,650/user/month fully loaded", "open_source": "~Rs 3,750-5,400/user/month fully loaded"},
        "implementation": "8-12 weeks mid-market, 16-24 weeks enterprise. Fixed fee, fixed timeline.",
        "results": ["120 reps Maharashtra: +34% visit adherence, +22% order value, 38% orders via WhatsApp, live in 10 weeks", "65 reps TN+KA: PSS 51 to 74 in 6 months, +41% scheme utilisation, 3.2x ROI in 4 months"]
    },
    "digiEnqash": {
        "status": "LIVE — included in digiSFA",
        "full_name": "digiEnqash — WhatsApp Commerce",
        "description": "WhatsApp ordering channel for retailers. 24/7 ordering, scheme eligibility, Razorpay payment links — no app download needed. Included in every digiSFA licence.",
        "result": "38% of orders via WhatsApp without rep involvement achieved by one customer"
    },
    "digiField360": {
        "status": "IN DEVELOPMENT — private beta Q2 2027",
        "full_name": "digiField360.ai — Field Service Management",
        "description": "AI-powered FSM for field technicians, service engineers, installation teams. Telecom, consumer electronics, FMCG service, industrial equipment.",
        "early_access": "Email sales@digicloudsolns.com mentioning digiField360 early access"
    }
}


# ── Page discovery ────────────────────────────────────────────────────────────
def _clean_urls(urls, base_host: str) -> list[str]:
    """Keep on-site content URLs, drop assets/archives/duplicates, preserve order."""
    seen, out = set(), []
    for u in urls:
        u = u.strip()
        if not u.startswith("http"):
            continue
        # Stay on our own site — sitemaps sometimes list external URLs.
        if base_host not in u:
            continue
        if any(pat in u for pat in SKIP_URL_PATTERNS):
            continue
        # www and non-www are the same page; normalise so we fetch it once.
        norm = u.replace("://www.", "://").rstrip("/") or u
        if norm in seen:
            continue
        seen.add(norm)
        out.append(u)
    return out


async def fetch_sitemap_urls(client: httpx.AsyncClient, url: str) -> list[str]:
    """Return the <loc> values from one sitemap, or [] if it isn't usable."""
    try:
        resp = await client.get(url, timeout=20, follow_redirects=True)
        resp.raise_for_status()
    except Exception as e:
        log.debug(f"Sitemap not available at {url}: {e}")
        return []
    # A missing sitemap often returns a styled 404 HTML page with status 200,
    # so check the body actually looks like XML before parsing it.
    if "<loc>" not in resp.text:
        return []
    soup = BeautifulSoup(resp.text, "html.parser")
    return [loc.get_text(strip=True) for loc in soup.find_all("loc")]


async def discover_urls() -> tuple[list[str], str]:
    """
    Find every content page on the site from its sitemap.

    Returns (urls, source) where source is "sitemap" or "fallback-list" so the
    sync log can record how the page list was obtained.
    """
    base_host = SITE_URL.split("://")[-1].replace("www.", "").rstrip("/")

    async with httpx.AsyncClient(headers={"User-Agent": "AriaKnowledgeBot/1.0 (digicloud.ai)"}) as client:
        for path in SITEMAP_URLS:
            entries = await fetch_sitemap_urls(client, SITE_URL.rstrip("/") + path)
            if not entries:
                continue

            # A sitemap index points at child sitemaps rather than pages.
            children = [u for u in entries if u.endswith(".xml")]
            if children:
                wanted = [c for c in children
                          if not any(skip in c.rsplit("/", 1)[-1] for skip in SKIP_SITEMAPS)]
                log.info(f"Sitemap index: {len(children)} child sitemaps, crawling {len(wanted)}")
                page_urls = []
                for child in wanted:
                    page_urls.extend(await fetch_sitemap_urls(client, child))
            else:
                page_urls = entries

            urls = _clean_urls(page_urls, base_host)
            if urls:
                log.info(f"Discovered {len(urls)} pages from {path}")
                return urls[:MAX_PAGES], "sitemap"

    # No sitemap worked — fall back so a plugin change can't wipe Aria's knowledge.
    log.warning("Sitemap discovery failed — falling back to PAGES_TO_CRAWL")
    return [SITE_URL.rstrip("/") + p for p in PAGES_TO_CRAWL], "fallback-list"


def check_expected_pages(crawled_urls: list[str]) -> list[str]:
    """Which PAGES_TO_CRAWL paths did discovery not find? Empty list = all present."""
    found = {u.replace("://www.", "://").rstrip("/") for u in crawled_urls}
    missing = []
    for path in PAGES_TO_CRAWL:
        expected = (SITE_URL.rstrip("/") + path).replace("://www.", "://").rstrip("/")
        if expected not in found:
            missing.append(path)
    return missing


# ── Page crawler ──────────────────────────────────────────────────────────────
async def fetch_page(client: httpx.AsyncClient, url: str) -> dict:
    """Fetch one page and extract clean, structured content."""
    try:
        resp = await client.get(url, timeout=15, follow_redirects=True)
        resp.raise_for_status()
    except Exception as e:
        log.warning(f"Failed to fetch {url}: {e}")
        return {"url": url, "error": str(e)}

    soup = BeautifulSoup(resp.text, "html.parser")

    # Remove navigation, footer, scripts, ads, social share, cookie banners
    for tag in soup.find_all([
        "nav", "footer", "script", "style", "noscript",
        "header", "aside", ".wp-block-navigation",
        ".site-footer", ".social-share", ".cookie-notice",
        ".slider-revolution", ".rev_slider",        # WordPress page builder
    ]):
        tag.decompose()

    # Extract page title
    title = ""
    if soup.find("h1"):
        title = soup.find("h1").get_text(strip=True)
    elif soup.find("title"):
        title = soup.find("title").get_text(strip=True).split("|")[0].strip()

    # Extract meta description
    meta_desc = ""
    meta = soup.find("meta", {"name": "description"}) or soup.find("meta", {"property": "og:description"})
    if meta:
        meta_desc = meta.get("content", "")

    # Extract headings and paragraphs
    content_parts = []
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "p", "li", "blockquote"]):
        text = tag.get_text(separator=" ", strip=True)
        if len(text) > 30:  # Skip very short fragments
            content_parts.append(text)

    # De-duplicate while preserving order
    seen = set()
    unique_parts = []
    for part in content_parts:
        key = part[:80]  # First 80 chars as dedup key
        if key not in seen:
            seen.add(key)
            unique_parts.append(part)

    full_text = "\n".join(unique_parts)

    return {
        "url": url,
        "title": title,
        "meta_description": meta_desc,
        "content": full_text[:8000],  # Cap at 8K chars per page
        "crawled_at": datetime.utcnow().isoformat(),
        "word_count": len(full_text.split()),
        "content_hash": hashlib.md5(full_text.encode()).hexdigest()
    }


async def crawl_website() -> list[dict]:
    """Discover every page on the site, then crawl them in batches."""
    urls, source = await discover_urls()
    log.info(f"Starting crawl of {len(urls)} pages on {SITE_URL} (source: {source})")

    results = []
    # Crawl in batches of 5 to be respectful to the server
    async with httpx.AsyncClient(headers={"User-Agent": "AriaKnowledgeBot/1.0 (digicloud.ai)"}) as client:
        for i in range(0, len(urls), 5):
            batch = urls[i:i + 5]
            batch_results = await asyncio.gather(*[fetch_page(client, url) for url in batch])
            results.extend(batch_results)
            if i + 5 < len(urls):
                await asyncio.sleep(1)  # 1-second pause between batches

    successful = [r for r in results if "error" not in r]
    failed = [r for r in results if "error" in r]
    log.info(f"Crawl complete: {len(successful)} success, {len(failed)} failed")

    missing = check_expected_pages([r["url"] for r in successful])
    if missing:
        log.warning(f"Expected pages not crawled: {', '.join(missing)}")

    # Stashed for the sync log — a plain list can't carry attributes.
    LAST_CRAWL_INFO["discovery_source"] = source
    LAST_CRAWL_INFO["missing_expected"] = missing
    return results


# ── Knowledge builder ─────────────────────────────────────────────────────────
def build_knowledge_json(crawled_pages: list[dict]) -> dict:
    """
    Assemble the structured knowledge base from crawled pages + product data.

    This is the file Aria reads. It's rebuilt from scratch on every sync.
    """
    successful = [p for p in crawled_pages if "error" not in p]

    # Extract company-level facts from the home page and about page
    home = next((p for p in successful if p["url"].rstrip("/") == SITE_URL.rstrip("/")), None)
    about = next((p for p in successful if "/salesforce-partner" in p["url"]), None)

    # Build the final knowledge structure
    knowledge = {
        "_meta": {
            "last_synced": datetime.utcnow().isoformat(),
            "pages_crawled": len(successful),
            "pages_failed": len([p for p in crawled_pages if "error" in p]),
            "source": SITE_URL,
            "next_auto_sync": "nightly at 02:00 UTC"
        },

        "company": {
            "name": "digiCloud Solutions",
            "tagline": "Your Trusted Salesforce Partner",
            "hq": "3rd Floor 301, Aspirations Building, Near Fab India, Baner Road, Pune, Maharashtra 411045",
            "phones": {
                "india": "+91 8889123457",
                "anz": "+61 452269106",
                "usa": "+1-202 852 2571"
            },
            "email": "sales@digicloudsolns.com",
            "website": SITE_URL,
            "about": (about or home or {}).get("meta_description", "digiCloud Solutions delivers modern, scalable Salesforce services worldwide."),
        },

        # All website page content — Aria reads this to answer any question
        "website_pages": [
            {
                "title": p["title"],
                "url": p["url"],
                "summary": p["meta_description"],
                "content": p["content"],
            }
            for p in successful if p.get("content")
        ],

        # Own products — always included regardless of whether on website yet
        "own_products": PRODUCT_KNOWLEDGE,

        # Salesforce-specific structured data
        "salesforce": {
            "clouds": "Sales Cloud, Service Cloud, Experience Cloud, Marketing Cloud, Financial Services Cloud, Education Cloud, Manufacturing Cloud, Automotive Cloud, Consumer Goods Cloud, Health Cloud, Agentforce, Tableau, MuleSoft",
            "service_types": "Consulting, Implementation (3-4 week go-live), Integration (MuleSoft, Jitterbit, REST, SAP, Oracle), Managed Services (24x7), App Development, Training",
            "industries": "Financial Services, Manufacturing, Automotive, Consumer Goods & Retail, Healthcare & Medical Devices, Real Estate & Construction, Travel & Hospitality, Logistics & Transportation",
        },

        # Quick-access structured contact info
        "contact": {
            "demo_email": "sales@digicloudsolns.com",
            "demo_link": "Contact us at sales@digicloudsolns.com or call +91 8889123457",
            "response_time": "within one business day"
        }
    }

    return knowledge


def append_sync_log(entry: dict):
    """Append one run to the sync log, keeping the last 50 entries."""
    log_entries = []
    if SYNC_LOG_FILE.exists():
        with open(SYNC_LOG_FILE, encoding="utf-8") as f:
            try: log_entries = json.load(f)
            except: pass
    log_entries.append(entry)
    log_entries = log_entries[-50:]
    with open(SYNC_LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(log_entries, f, indent=2)


def save_knowledge(knowledge: dict, trigger: str = "manual"):
    """Save knowledge JSON and record the run in the sync log."""
    with open(KNOWLEDGE_FILE, "w", encoding="utf-8") as f:
        json.dump(knowledge, f, indent=2, ensure_ascii=False)
    log.info(f"Knowledge saved to {KNOWLEDGE_FILE} ({KNOWLEDGE_FILE.stat().st_size // 1024}KB)")

    crawled = knowledge["_meta"]["pages_crawled"]
    failed  = knowledge["_meta"]["pages_failed"]

    # A handful of failures is normal — the sitemap lists a few dead URLs the web
    # team never cleaned up. Only flag "partial" when enough pages fail that the
    # knowledge base is meaningfully thinner, so the status stays meaningful
    # instead of reading "partial" forever.
    total = crawled + failed
    degraded = failed > max(5, total * 0.15)
    missing = LAST_CRAWL_INFO.get("missing_expected", [])

    if missing:
        status = "partial"
        reason = f"{crawled} pages crawled, missing expected: {', '.join(missing)}"
    elif degraded:
        status = "partial"
        reason = f"{crawled} pages crawled, {failed} failed"
    else:
        status = "success"
        reason = (f"{crawled} pages crawled" if failed == 0
                  else f"{crawled} pages crawled, {failed} dead links skipped")

    append_sync_log({
        "synced_at": knowledge["_meta"]["last_synced"],
        "trigger": trigger,
        "status": status,
        "reason": reason,
        "pages_crawled": crawled,
        "pages_failed": failed,
        "discovery_source": LAST_CRAWL_INFO.get("discovery_source", "unknown"),
        "missing_expected": LAST_CRAWL_INFO.get("missing_expected", []),
        "file_size_kb": KNOWLEDGE_FILE.stat().st_size // 1024,
    })


async def run_full_sync(trigger: str = "manual"):
    """Full sync cycle: crawl → build → save."""
    log.info(f"Knowledge sync started (trigger: {trigger})")
    try:
        pages = await crawl_website()
        knowledge = build_knowledge_json(pages)
        save_knowledge(knowledge, trigger)
        log.info(f"Sync complete. {knowledge['_meta']['pages_crawled']} pages indexed.")
        return knowledge["_meta"]
    except Exception as e:
        log.error(f"Sync failed: {e}")
        # Record the failure too — without this a run that dies before
        # save_knowledge() leaves no trace, and a month of failed nightly
        # syncs looks exactly like a month of no syncs at all.
        append_sync_log({
            "synced_at": datetime.utcnow().isoformat(),
            "trigger": trigger,
            "status": "failed",
            "reason": f"{type(e).__name__}: {e}"[:300],
            "pages_crawled": 0,
            "pages_failed": len(PAGES_TO_CRAWL),
            "file_size_kb": KNOWLEDGE_FILE.stat().st_size // 1024 if KNOWLEDGE_FILE.exists() else 0,
        })
        raise


# ── FastAPI app ────────────────────────────────────────────────────────────────
app = FastAPI(title="Aria Knowledge Sync", description="Auto-updates Aria's knowledge from the website")


@app.get("/health")
async def health():
    """Check sync status."""
    log_entries = []
    if SYNC_LOG_FILE.exists():
        with open(SYNC_LOG_FILE) as f:
            try: log_entries = json.load(f)
            except: pass
    last_sync = log_entries[-1] if log_entries else None
    kb_exists = KNOWLEDGE_FILE.exists()
    return {
        "status": "ok",
        "knowledge_file_exists": kb_exists,
        "knowledge_file_kb": KNOWLEDGE_FILE.stat().st_size // 1024 if kb_exists else 0,
        "last_sync": last_sync,
        "pages_configured": len(PAGES_TO_CRAWL)
    }


@app.post("/sync/manual")
async def manual_sync(background_tasks: BackgroundTasks):
    """
    Trigger a manual sync immediately.
    Call this from your deploy pipeline or any time you want to force an update.

    curl -X POST http://localhost:8001/sync/manual
    """
    background_tasks.add_task(run_full_sync, "manual-api")
    return {"status": "sync_started", "message": "Knowledge sync running in background. Check /health in ~30 seconds."}


@app.post("/wp-hook")
async def wordpress_webhook(request: Request, background_tasks: BackgroundTasks):
    """
    WordPress webhook endpoint.
    Fires automatically when you publish or update any page/post.

    WordPress plugin code (add to your theme's functions.php or a custom plugin):

    function aria_notify_on_publish($post_id, $post, $update) {
        if ($post->post_status !== 'publish') return;
        if (defined('DOING_AUTOSAVE') && DOING_AUTOSAVE) return;

        $secret = 'your-wp-webhook-secret';  // Must match WP_WEBHOOK_SECRET in .env
        $payload = json_encode([
            'post_id'   => $post_id,
            'post_type' => $post->post_type,
            'title'     => $post->post_title,
            'url'       => get_permalink($post_id),
            'action'    => $update ? 'updated' : 'published',
            'timestamp' => time(),
        ]);
        $signature = 'sha256=' . hash_hmac('sha256', $payload, $secret);

        wp_remote_post('https://your-aria-backend.com/wp-hook', [
            'body'    => $payload,
            'headers' => [
                'Content-Type'       => 'application/json',
                'X-WP-Signature'     => $signature,
            ],
            'timeout' => 5,
        ]);
    }
    add_action('save_post', 'aria_notify_on_publish', 10, 3);
    """
    import hmac as hmaclib, hashlib as hashlibmod

    body = await request.body()

    # Verify the request is genuinely from your WordPress site
    if WP_WEBHOOK_SECRET and WP_WEBHOOK_SECRET != "your-secret-here":
        sig = request.headers.get("X-WP-Signature", "")
        expected = "sha256=" + hmaclib.new(
            WP_WEBHOOK_SECRET.encode(), body, hashlibmod.sha256
        ).hexdigest()
        if not hmaclib.compare_digest(sig, expected):
            raise HTTPException(status_code=403, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
        post_type = payload.get("post_type", "unknown")
        title = payload.get("title", "")
        action = payload.get("action", "")
        url = payload.get("url", "")
        log.info(f"WordPress webhook: {action} '{title}' ({post_type}) at {url}")
    except Exception:
        payload = {}

    # Only re-sync for meaningful content types
    meaningful_types = {"page", "post", "product", "service", "case_study"}
    post_type = payload.get("post_type", "page")
    if post_type not in meaningful_types:
        return {"status": "skipped", "reason": f"post_type '{post_type}' not tracked"}

    # Run sync in background so WordPress doesn't wait
    background_tasks.add_task(run_full_sync, f"wp-webhook:{post_type}:{payload.get('title','')[:30]}")

    return {
        "status": "sync_queued",
        "message": f"Knowledge sync triggered by '{title}' ({action}). Aria will be updated in ~30 seconds."
    }


@app.get("/sync/status")
async def sync_status():
    """View the last 10 sync runs."""
    if not SYNC_LOG_FILE.exists():
        return {"syncs": [], "message": "No syncs recorded yet. POST to /sync/manual to run the first one."}
    with open(SYNC_LOG_FILE) as f:
        entries = json.load(f)
    return {"syncs": entries[-10:], "total_syncs": len(entries)}


@app.get("/knowledge/preview")
async def knowledge_preview():
    """Preview the current knowledge base (without full page content for brevity)."""
    if not KNOWLEDGE_FILE.exists():
        return {"error": "No knowledge file yet. Run /sync/manual first."}
    with open(KNOWLEDGE_FILE) as f:
        kb = json.load(f)
    return {
        "meta": kb.get("_meta"),
        "company": kb.get("company"),
        "own_products": list(kb.get("own_products", {}).keys()),
        "pages_indexed": len(kb.get("website_pages", [])),
        "page_titles": [p["title"] for p in kb.get("website_pages", []) if p.get("title")]
    }


# ── Scheduler: nightly sync at 2 AM UTC ──────────────────────────────────────
@app.on_event("startup")
async def start_scheduler():
    """Start the background scheduler for nightly auto-sync."""
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            run_full_sync,
            "cron",
            hour=2,
            minute=0,
            kwargs={"trigger": "nightly-scheduler"},
            id="nightly_sync"
        )
        scheduler.start()
        log.info("Nightly sync scheduler started (runs at 02:00 UTC daily)")
    except ImportError:
        log.warning("apscheduler not installed — nightly auto-sync disabled. pip install apscheduler")

    # Run an initial sync on startup if no knowledge file exists
    if not KNOWLEDGE_FILE.exists():
        log.info("No knowledge file found — running initial sync...")
        asyncio.create_task(run_full_sync("startup"))


# ── How Aria reads the knowledge ──────────────────────────────────────────────
"""
In your Aria backend (aria_whatsapp_backend.py), replace the static DIGICLOUD_KB string with:

    import json
    from pathlib import Path

    def load_knowledge() -> str:
        kb_path = Path('./knowledge/company.json')
        if not kb_path.exists():
            return "Knowledge base not yet synced. Run the sync service."
        with open(kb_path) as f:
            kb = json.load(f)

        # Build a compact text representation for the GPT-4o system prompt
        parts = []

        # Company info
        c = kb.get('company', {})
        parts.append(f"COMPANY: {c.get('name')} — {c.get('tagline')}")
        parts.append(f"HQ: {c.get('hq')}")
        parts.append(f"Contact: India {c.get('phones', {}).get('india')} | ANZ {c.get('phones', {}).get('anz')} | USA {c.get('phones', {}).get('usa')}")
        parts.append(f"Email: {c.get('email')}")

        # Own products
        for name, product in kb.get('own_products', {}).items():
            parts.append(f"\\nPRODUCT: {product.get('full_name')} ({product.get('status')})")
            parts.append(product.get('description', ''))
            if 'features' in product:
                parts.append("Features: " + " | ".join(product['features']))
            if 'results' in product:
                parts.append("Results: " + " | ".join(product['results']))

        # Website content (summarised per page)
        parts.append("\\nWEBSITE CONTENT:")
        for page in kb.get('website_pages', []):
            if page.get('content'):
                # Include first 500 chars of each page — enough for context
                parts.append(f"\\n[{page['title']}] {page['content'][:500]}")

        return "\\n".join(parts)

    # Use in your system prompt:
    DIGICLOUD_KB = load_knowledge()

This means:
  - Every time the sync service updates knowledge/company.json,
    the NEXT conversation with Aria automatically uses the new content.
  - No restart needed if you use load_knowledge() at the start of each request
    (rather than once at module load time).

For truly real-time updates without restart, call load_knowledge() inside
get_aria_reply() instead of at module level.
"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("aria_knowledge_sync:app", host="0.0.0.0", port=8001, reload=True)


"""
══════════════════════════════════════════════════════════════════════════════
COMPLETE SETUP GUIDE FOR YOUR DEVELOPER
══════════════════════════════════════════════════════════════════════════════

STEP 1 — Install dependencies
──────────────────────────────
pip install fastapi uvicorn httpx beautifulsoup4 apscheduler python-dotenv

STEP 2 — Configure .env
────────────────────────
SITE_URL=https://www.digicloudsolns.com
WP_WEBHOOK_SECRET=choose-any-strong-random-string
KNOWLEDGE_DIR=./knowledge

STEP 3 — Run the sync service
──────────────────────────────
uvicorn aria_knowledge_sync:app --host 0.0.0.0 --port 8001

On startup it:
  - Creates the knowledge/ directory
  - Runs an initial crawl of all 23 pages on digicloudsolns.com
  - Saves knowledge/company.json
  - Starts the nightly 2 AM UTC auto-sync scheduler

STEP 4 — Install the WordPress webhook (one-time)
──────────────────────────────────────────────────
In WordPress admin:
  Appearance → Theme File Editor → functions.php (or use a custom plugin)
  Paste the PHP code from the /wp-hook docstring above.
  Change 'your-wp-webhook-secret' to match WP_WEBHOOK_SECRET in .env.
  Change the URL to your deployed sync service URL.

From now on: every time you publish or update a page in WordPress,
Aria's knowledge updates automatically within ~30 seconds.

STEP 5 — Add new pages automatically
──────────────────────────────────────
When you create a NEW product page (e.g. /digianalytics/):
  EITHER:
    A) Add the path to PAGES_TO_CRAWL in this file (one line of code)
    B) Do nothing — the WordPress webhook will trigger a full crawl
       which discovers it if it's linked from the pages already crawled

For truly zero-maintenance: use Option B — the webhook crawls the full
site on every publish, so new pages are discovered automatically.

STEP 6 — Connect to Aria
──────────────────────────
In aria_whatsapp_backend.py, replace the static DIGICLOUD_KB string
with the dynamic load_knowledge() function shown in the docstring above.

QUICK TEST:
  # Check sync status
  curl http://localhost:8001/health

  # Run manual sync
  curl -X POST http://localhost:8001/sync/manual

  # Preview what Aria knows
  curl http://localhost:8001/knowledge/preview

  # Simulate a WordPress publish event
  curl -X POST http://localhost:8001/wp-hook \\
    -H "Content-Type: application/json" \\
    -d '{"post_type":"page","title":"digiSFA Product Page","action":"published","url":"https://digicloudsolns.com/digisfa/"}'

══════════════════════════════════════════════════════════════════════════════
WHAT HAPPENS WHEN YOU LAUNCH A NEW PRODUCT
══════════════════════════════════════════════════════════════════════════════

Scenario: You launch digiAnalytics in 2027 and publish a page on your website.

WITHOUT this system:
  → You need our help to update the knowledge base + redeploy Aria
  → Could take days or weeks
  → Aria gives wrong/outdated answers in the meantime

WITH this system:
  1. You write and publish the digiAnalytics page in WordPress
  2. WordPress fires the webhook to /wp-hook within seconds
  3. Sync service crawls all pages including the new /digianalytics/ page
  4. knowledge/company.json is rebuilt with all new content
  5. Next visitor who asks Aria "what is digiAnalytics?" gets a correct answer
  → Total time from publish to Aria knowing: ~30 seconds
  → Developer involvement: zero

══════════════════════════════════════════════════════════════════════════════
OPTIONAL UPGRADE: RAG (vector search) for large content libraries
══════════════════════════════════════════════════════════════════════════════

When you have 50+ pages, case studies, PDFs, and blog posts,
the above approach (stuffing all content into GPT prompt) hits limits.

The upgrade path is RAG (Retrieval-Augmented Generation):
  1. Each page's content is converted to a vector embedding (OpenAI or free)
  2. Stored in a vector database (Chroma DB — free, or Pinecone — cloud)
  3. At query time: user's question is embedded, most relevant pages retrieved
  4. Only those pages are sent to GPT-4o (saves tokens + improves accuracy)

We can build this upgrade for you when you're ready.
Trigger: when your website has 30+ pages of meaningful content.

══════════════════════════════════════════════════════════════════════════════
"""
