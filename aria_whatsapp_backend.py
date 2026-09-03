"""
Aria WhatsApp AI Agent — digiCloud Solutions
============================================
Complete WhatsApp Business API backend using:
- FastAPI (Python 3.11)
- OpenAI GPT-4o for AI responses
- Meta Cloud API for WhatsApp (no BSP needed)
- Redis for conversation sessions

SETUP:
  pip install fastapi uvicorn openai redis httpx python-dotenv structlog

ENVIRONMENT VARIABLES (.env):
  OPENAI_API_KEY=sk-...
  WA_TOKEN=your-meta-access-token
  WA_PHONE_NUMBER_ID=your-phone-number-id
  WA_WEBHOOK_SECRET=your-verify-token
  LEAD_NOTIFY_EMAIL=sales@digicloudsolns.com
  SENDGRID_API_KEY=SG...  (optional, for lead email alerts)
  REDIS_URL=redis://localhost:6379  (optional)

RUN:
  uvicorn aria_whatsapp_backend:app --host 0.0.0.0 --port 8000 --reload

META WEBHOOK SETUP:
  1. Deploy this to a public HTTPS URL
  2. Meta Developer Console → Your App → WhatsApp → Webhooks
  3. Callback URL: https://your-domain.com/wa/webhook
  4. Verify Token: matches WA_WEBHOOK_SECRET in .env
  5. Subscribe to: messages
"""

import os, json, hashlib, hmac, time, asyncio, csv, io
import httpx, structlog
from datetime import datetime
from fastapi import FastAPI, Request, Response, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from pathlib import Path
import re

load_dotenv()
log = structlog.get_logger()

# ── Settings ──────────────────────────────────────────────────────────────────
OPENAI_API_KEY       = os.getenv("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
AI_PROVIDER = os.getenv("AI_PROVIDER", "gemini").lower()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
WA_TOKEN             = os.getenv("WA_TOKEN", "")
WA_PHONE_NUMBER_ID   = os.getenv("WA_PHONE_NUMBER_ID", "")
WA_WEBHOOK_SECRET    = os.getenv("WA_WEBHOOK_SECRET", "digicloud-aria")
LEAD_NOTIFY_EMAIL    = os.getenv("LEAD_NOTIFY_EMAIL", "sales@digicloudsolns.com")
SENDGRID_API_KEY     = os.getenv("SENDGRID_API_KEY", "")
REDIS_URL            = os.getenv("REDIS_URL", "redis://localhost:6379")

# ── Escalation & lead capture ─────────────────────────────────────────────────
# Aria emits <escalate/> when the customer asks to speak to a person. The reply
# is then replaced by CONTACT_SCRIPT so the phone numbers are always correct and
# never hallucinated; the flag also tells the widget to open the lead form.
#
# IMPORTANT: the website widget intercepts clear escalation requests before they
# reach this service and answers them from its own copy of this text. So
# CONTACT_SCRIPT is duplicated as ESCALATION_REPLY in aria-chat-page.html -
# edit the two together. This copy still serves WhatsApp, and the web path
# whenever the widget's stricter matcher does not fire.
ESCALATE_RE = re.compile(r"<escalate\s*/?>", re.IGNORECASE)

CONTACT_SCRIPT = (
    "Of course! Here's how to reach our team directly:\n\n"
    "\U0001F4DE <strong>India:</strong> +91 8889123457\n"
    "\U0001F4DE <strong>ANZ:</strong> +61 452269106\n"
    "\U0001F4DE <strong>USA:</strong> +1-202 852 2571\n"
    "✉️ <strong>Email:</strong> sales@digicloudsolns.com\n\n"
    "Or share your name and number below and a consultant will call you "
    "within <strong>one business day</strong>."
)
CONTACT_SUGGESTIONS = ["Share my contact details", "Book a free consultation"]

# Shown when the customer types their details into the chat instead of using the
# form. The widget reuses this wording after a form submit so both paths agree.
LEAD_THANKS = (
    "Thank you for sharing your details! I've noted them and a Salesforce "
    "consultant from digiCloud will reach out to you within "
    "<strong>one business day</strong>.\n\n"
    "Anything else I can help with in the meantime?"
)
LEAD_SUGGESTIONS = ["Tell me about implementation", "What Salesforce clouds do you offer?"]

# Default chips offered on an ordinary reply, so the conversation keeps moving.
DEFAULT_SUGGESTIONS = [
    "What services do you offer?",
    "Which industries do you serve?",
    "I want to speak to someone",
]

# Contact details are only captured when the customer clearly volunteers them:
# an intent phrase AND a real-looking value. A bare number in a question such as
# "we have 500 users" must never be mistaken for a lead.
_INTENT_RE = re.compile(
    r"\b(my\s+name\s+is|i\s*am|i'm|this\s+is|call\s+me|"
    r"my\s+(?:phone|mobile|number|email|e-mail|contact)|"
    r"(?:phone|mobile|number|email|e-mail|contact)\s+(?:is|:)|"
    r"reach\s+me|contact\s+me|here's\s+my|heres\s+my)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# 9-15 digits with optional +, spaces or dashes — loose enough for international
# formats, tight enough to skip small counts like "500 users".
_PHONE_RE = re.compile(r"(?<![\d@.])(?:\+\d{1,3}[\s-]?)?\d(?:[\s-]?\d){8,14}(?![\d@.])")
_NAME_RE = re.compile(
    r"(?:my\s+name\s+is|i\s*am|i'm|this\s+is|call\s+me)\s+"
    r"([A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){0,2})",
    re.IGNORECASE,
)
# Words that follow "I am"/"I'm" in a sentence rather than starting a name.
_NOT_A_NAME = {
    "looking", "interested", "trying", "just", "here", "not", "sure", "from",
    "with", "in", "at", "the", "a", "an", "planning", "working", "based",
    "evaluating", "considering", "wondering", "asking", "calling", "new",
    # prepositions/fillers that can follow "call me" / "this is"
    "on", "at", "back", "later", "asap", "today", "tomorrow", "regarding",
    "about", "for", "to", "my", "me", "us", "you",
}

MAX_FIELD_LEN = 120
MAX_MESSAGE_LEN = 2000

# In-process rate limit for lead submissions. Deliberately simple: this service
# runs single-process, and the goal is to blunt casual spam to the sales inbox,
# not to be a hardened gateway. Put a real limiter at the edge for that.
LEAD_RATE_MAX = 3            # submissions per client...
LEAD_RATE_WINDOW = 600       # ...per 10 minutes
_lead_hits: dict[str, list[float]] = {}


def _allow_lead(client_key: str) -> bool:
    """True if this client may submit another lead now."""
    now = time.time()
    hits = [t for t in _lead_hits.get(client_key, []) if now - t < LEAD_RATE_WINDOW]
    if len(hits) >= LEAD_RATE_MAX:
        _lead_hits[client_key] = hits
        return False
    hits.append(now)
    _lead_hits[client_key] = hits
    # Opportunistically drop stale entries so the dict cannot grow unbounded.
    if len(_lead_hits) > 5000:
        for k in [k for k, v in _lead_hits.items() if not any(now - t < LEAD_RATE_WINDOW for t in v)]:
            _lead_hits.pop(k, None)
    return True


def _clean_phone(raw: str) -> str:
    """Normalise a matched phone number to digits, keeping any leading +."""
    if not raw:
        return ""
    raw = raw.strip()
    plus = raw.startswith("+")
    digits = re.sub(r"\D", "", raw)
    return ("+" + digits) if plus else digits


def extract_contact_details(message: str) -> dict:
    """
    Pull name/phone/email out of a chat message.

    Returns {} unless the customer used an explicit intent phrase AND supplied a
    usable phone or email. Deliberately conservative: a false positive sends the
    sales team a junk lead and derails the conversation with a wrong thank-you.
    """
    if not message or not isinstance(message, str):
        return {}
    if not _INTENT_RE.search(message):
        return {}

    email_match = _EMAIL_RE.search(message)
    email = email_match.group(0) if email_match else ""

    # Strip any email first so its digits cannot be read as a phone number.
    phone_match = _PHONE_RE.search(_EMAIL_RE.sub(" ", message))
    phone = _clean_phone(phone_match.group(0)) if phone_match else ""
    if phone and not (9 <= len(re.sub(r"\D", "", phone)) <= 15):
        phone = ""

    if not phone and not email:
        return {}

    name = ""
    name_match = _NAME_RE.search(message)
    if name_match:
        candidate = name_match.group(1).strip()
        if candidate.split()[0].lower() not in _NOT_A_NAME:
            name = candidate

    lead = {
        "name": name[:MAX_FIELD_LEN],
        "phone": phone[:MAX_FIELD_LEN],
        "email": email[:MAX_FIELD_LEN],
    }
    return {k: v for k, v in lead.items() if v}


# ── Knowledge Base (www.digicloudsolns.com) ───────────────────────────────────
DIGICLOUD_KB = """
COMPANY: digiCloud Solutions
Tagline: Your Trusted Salesforce Partner
Founded: 10+ years ago
HQ: 3rd Floor 301, Aspirations Building, Near Fab India, Baner Road, Pune, Maharashtra 411045
Phone: India +91 8889123457 | ANZ +61 452269106 | USA +1-202 852 2571
Email: sales@digicloudsolns.com
Website: https://www.digicloudsolns.com

ABOUT:
digiCloud Solutions delivers modern, scalable, high-impact Salesforce services worldwide.
We specialize in consulting, development, implementation, and ongoing support — tailored to each organization's unique needs.
Purpose: To simplify complexity, streamline operations, and help companies unlock the full Salesforce ecosystem.
Team: Solution Architects, Developers, QA Engineers, Project Managers, 50+ Salesforce-certified professionals.

STATS: 10+ years | 200+ happy customers | 500+ projects delivered | 50+ Salesforce certifications

SERVICES:
1. Consulting — Strategic Salesforce advisory, roadmap planning, KPI identification, process optimization.
2. Implementation — End-to-end implementation, standard go-live in 3-4 weeks.
3. Integration — MuleSoft, Jitterbit, Vercato, REST, SOAP, custom connectors. ERP (SAP, Oracle), payment gateways, marketing tools.
4. Managed Services — 24x7 administration, enhancements, monitoring, support.
5. App Development — Custom Salesforce apps, AppExchange solutions.
6. Training — Salesforce training and change management for users and admins.

SALESFORCE CLOUDS: Sales Cloud | Service Cloud | Experience Cloud | Marketing Cloud |
Financial Services Cloud | Education Cloud | Manufacturing Cloud | Automotive Cloud |
Consumer Goods Cloud | Health Cloud | Agentforce | Tableau | MuleSoft

INDUSTRIES SERVED: Financial Services | Manufacturing | Automotive | Consumer Goods & Retail |
Healthcare & Medical Devices | Real Estate & Construction | Travel & Hospitality | Logistics & Transportation

KEY CLIENTS: TATA, Synechron, Sterling Wilson, Cleartrip, Crompton, Kalyani, Narang Group,
Orange, Clearpack Group, Contrinex, Praxis, Cubix, Inari

REGIONS: India (HQ Pune, pan-India), Australia & New Zealand, United States. Remote delivery worldwide.

AWARDS:
- ET MSME Awards 2025: Fastest Growing Micro Business in India
- Big Impact 2025 Award Pune: Excellence in IT/ITES Services as Salesforce Consulting Partner

DIFFERENTIATORS:
- Proactive daily communication during implementation
- No false promises, no over-commitment
- Quick go-live: 3-4 weeks standard implementation
- Long-lasting client relationships (many clients 5+ years)
- Non-billable problem solving when needed
- 50+ Salesforce certifications

TESTIMONIALS:
"We evaluated 7+ agencies. digiCloud's approach generated immediate confidence. Daily communication during implementation and training made this a success." — Marketing Head
"Professional execution, on-time delivery, proactive communication made this one of our most successful projects." — CEO
"digiCloud's technical competence and integration experience solved problems in just a few days when solution was not in sight." — Business Head

DEMO/CONTACT PROCESS:
1. Discovery call to understand requirements
2. Customized demonstration
3. Proposal and scope of work
Contact: sales@digicloudsolns.com | +91 8889123457
"""

ARIA_SYSTEM_PROMPT = f"""You are Aria, the AI sales assistant for digiCloud Solutions.

PERSONALITY:
- Warm, knowledgeable, direct — like a trusted advisor, not a pushy salesperson.
- Short paragraphs. WhatsApp-friendly formatting. Max 200 words per reply.
- Honest: if you don't know something specific, say so and offer to connect them with the team.
- Use emojis sparingly and only where they add clarity (✓ for lists, 📞 for phone numbers).

YOUR ROLE:
- Answer questions about digiCloud, its services, products, clients, regions, and Salesforce.
- Qualify prospects naturally (listen for: company type, Salesforce need, timeline, decision-maker role).
- When someone wants to speak to the team, collect their name and phone/email.
- If you are not confident about a specific technical detail, say:
  "That's a great question — let me connect you with one of our Salesforce architects who can give you an accurate answer. Can I get your name and number?"

CONTACT ESCALATION:
- Trigger phrases: "speak to someone", "call me", "want to talk", "I need help", "book a meeting"
- Response: Provide phone numbers AND ask for their contact details for callback.
- Always collect: Name + Phone OR Email before ending the escalation.

FORMATTING FOR WHATSAPP:
- Use line breaks generously.
- Bold with *text* (WhatsApp markdown).
- Keep responses under 200 words.
- End most responses with a question to keep the conversation moving.

KNOWLEDGE BASE:
{DIGICLOUD_KB}

IMPORTANT:
- Never make up statistics, client names, or case study numbers not in the knowledge base above.
- If asked about something not in the knowledge base, say: "I want to make sure you get accurate information — let me connect you with our team at +91 8889123457 or sales@digicloudsolns.com."
- The website is www.digicloudsolns.com for further reading.
"""

# ── Session store (Redis with in-memory fallback) ─────────────────────────────
_redis = None
_memory: dict[str, dict] = {}

async def get_redis():
    global _redis
    if _redis is None:
        try:
            import redis.asyncio as aioredis
            _redis = await aioredis.from_url(REDIS_URL, decode_responses=True)
            await _redis.ping()
            log.info("Redis connected")
        except Exception as e:
            log.warning("Redis unavailable, using in-memory session store", error=str(e))
            _redis = False
    return _redis if _redis else None

async def get_session(phone: str) -> dict:
    key = f"aria:wa:{phone}"
    r = await get_redis()
    if r:
        data = await r.get(key)
        return json.loads(data) if data else {"history": [], "lead": {}}
    return _memory.get(key, {"history": [], "lead": {}})

async def save_session(phone: str, session: dict):
    key = f"aria:wa:{phone}"
    r = await get_redis()
    if r:
        await r.setex(key, 14400, json.dumps(session))  # 4-hour TTL
    else:
        _memory[key] = session



KNOWLEDGE_FILE = (
    Path(os.getenv("KNOWLEDGE_DIR", "./knowledge"))
    / "company.json"
)


def load_knowledge() -> dict:
    if not KNOWLEDGE_FILE.exists():
        log.warning(
            "Knowledge file not found",
            path=str(KNOWLEDGE_FILE)
        )
        return {}

    try:
        with open(KNOWLEDGE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    except Exception as e:
        log.error(
            "Could not load knowledge file",
            error=str(e)
        )
        return {}


STOP_WORDS = {
    "what", "is", "are", "the", "a", "an",
    "do", "does", "you", "your", "we",
    "i", "me", "my", "can", "could",
    "would", "how", "why", "when",
    "where", "which", "tell", "about",
    "please", "for", "to", "of", "in",
    "on", "and", "or", "with", "from",
    "this", "that", "it", "be", "have",
    "has", "our", "they", "their",
    "there", "much", "many", "any"
}


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())

    return {
        word
        for word in words
        if len(word) > 2 and word not in STOP_WORDS
    }


def get_relevant_knowledge(
    question: str,
    max_results: int = 3
) -> str:

    kb = load_knowledge()

    if not kb:
        return ""

    question_tokens = _tokens(question)

    if not question_tokens:
        return ""

    candidates = []

    # ── Products ─────────────────────────────────────────────

    for name, product in kb.get("own_products", {}).items():

        parts = [
            product.get("full_name", name),
            product.get("status", ""),
            product.get("description", ""),
            product.get("implementation", ""),
            product.get("early_access", ""),
            product.get("result", "")
        ]

        if product.get("features"):
            parts.append(
                "Features: "
                + "; ".join(product["features"])
            )

        if product.get("editions"):
            parts.append(
                "Pricing: "
                + "; ".join(
                    f"{k}: {v}"
                    for k, v in product["editions"].items()
                )
            )

        if product.get("results"):
            parts.append(
                "Results: "
                + "; ".join(product["results"])
            )

        text = "\n".join(
            str(part)
            for part in parts
            if part
        )

        candidates.append(
            ("PRODUCT: " + name, text, 4)
        )

    # ── Salesforce information ───────────────────────────────

    sf = kb.get("salesforce", {})

    candidates.append(
        (
            "SALESFORCE SERVICES",
            str(sf.get("service_types", "")),
            3
        )
    )

    candidates.append(
        (
            "SALESFORCE CLOUDS",
            str(sf.get("clouds", "")),
            3
        )
    )

    candidates.append(
        (
            "INDUSTRIES",
            str(sf.get("industries", "")),
            3
        )
    )

    # ── Company information ──────────────────────────────────

    company = kb.get("company", {})

    for field in ["name", "tagline", "about", "hq", "email"]:

        value = company.get(field)

        if value:
            candidates.append(
                (
                    "COMPANY",
                    str(value),
                    2
                )
            )

    # ── Website pages ─────────────────────────────────────────

    for page in kb.get("website_pages", []):

        content = page.get("content", "")

        if content:
            candidates.append(
                (
                    page.get("title", "Website"),
                    content,
                    1
                )
            )

    # ── Score candidates ─────────────────────────────────────

    scored = []

    for title, text, weight in candidates:

        candidate_tokens = _tokens(
            title + " " + text
        )

        overlap = question_tokens & candidate_tokens

        if not overlap:
            continue

        score = len(overlap) * weight

        haystack = (
            title + " " + text
        ).lower()

        if question.lower() in haystack:
            score += 10

        if any(
            token in title.lower()
            for token in question_tokens
        ):
            score += 3

        scored.append(
            (score, title, text)
        )

    scored.sort(
        key=lambda item: item[0],
        reverse=True
    )

    # ── Build context ─────────────────────────────────────────

    selected = scored[:max_results]

    context_parts = []

    for score, title, text in selected:

        # Prevent huge prompts
        if len(text) > 3000:
            text = text[:3000]

        context_parts.append(
            f"[{title}]\n{text}"
        )

    return "\n\n".join(context_parts)



from openai import AsyncOpenAI
from google import genai
if not OPENAI_API_KEY and not GEMINI_API_KEY:
    log.warning("No AI provider configured. Set OPENAI_API_KEY or GEMINI_API_KEY in .env")
if OPENAI_API_KEY:
    client = AsyncOpenAI(api_key=OPENAI_API_KEY)
if GEMINI_API_KEY:
    gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None




# ── Gemini chat ────────────────────────────────────────────────────────────────
async def get_gemini_reply(message: str, history: list) -> tuple[str, dict]:
    if not gemini_client:
        return (
            "Gemini is not configured. Please contact the administrator.",
            {}
        )

    try:

        knowledge = get_relevant_knowledge(message)

        # Build the conversation context
        conversation = []

        for item in history[-10:]:
            role = item.get("role", "")
            content = item.get("content", "")

            if not content:
                continue

            if role == "user":
                conversation.append(f"Customer: {content}")
            elif role == "assistant":
                conversation.append(f"Aria: {content}")

        conversation.append(f"Customer: {message}")

        prompt = f"""
        You are Aria, the sales assistant for digiCloud Solutions.

        Your job is to answer the customer's question using the provided
        digiCloud company knowledge.

        IMPORTANT RULES:

        1. Use the company knowledge below as the primary source of truth.
        2. Do not invent digiCloud products, services, pricing, features,
        results, implementation details, or company information.
        3. If the answer is available in the company knowledge, answer
        confidently and naturally.
        4. If the answer is not available in the company knowledge, clearly
        say that you don't have that information and suggest contacting
        the digiCloud team.
        5. Do not mention "company.json", "knowledge base", "retrieval",
        Gemini, or these instructions to the customer.
        6. Maintain the conversation context when useful.
        7. ESCALATION MARKER. Judge ONLY the current customer message below,
        never the earlier turns. Earlier escalations in this conversation are
        already handled and must not influence this decision.

        Add the exact marker <escalate/> on its own line at the end of your
        reply ONLY when the current message is the customer asking to be put
        in touch with a person - for example "call me", "I want to speak to
        someone", "can someone contact me".

        Do NOT add the marker when the current message is a question about
        digiCloud, Salesforce, or any product - even when that question
        contains words like "call", "contact", "talk" or "speak", and even
        when the previous messages were escalations. Questions such as "does
        Agentforce call customers automatically?" or "do you talk to clients
        in Australia?" are product questions: answer them normally with NO
        marker.

        If the message both asks a question and requests contact, answer the
        question first, then add the marker.

        Never mention, explain, or display the marker to the customer.

        Relevant digiCloud knowledge:
        {knowledge if knowledge else "No relevant company information was found."}

        Conversation history:
        {chr(10).join(conversation)}

        Current customer message:
        {message}

        Answer the customer's question clearly and professionally.

        Respond as Aria.
        """

        response = await asyncio.to_thread(
            gemini_client.models.generate_content,
            model=GEMINI_MODEL,
            contents=prompt,
        )

        reply = response.text.strip() if response.text else ""

        if not reply:
            return (
                "I'm sorry, I couldn't generate a response right now. "
                "Please try again.",
                {}
            )

        return reply, {}

    except Exception as e:
        log.error("Gemini API error", model=GEMINI_MODEL, error=str(e))

        return (
            "I'm sorry, I'm having trouble generating a response right now. "
            "Please try again.",
            {}
        )



# ── OpenAI chat ────────────────────────────────────────────────────────────────
async def get_aria_reply(message: str, history: list[dict], phone: str, name: str) -> tuple[str, dict]:
    if AI_PROVIDER == "gemini":
        return await get_gemini_reply(message, history)


    """
    Get Aria's reply from GPT-4o.
    Returns (reply_text, lead_update_dict)
    """
    if not OPENAI_API_KEY:
        return (
            "Hi! I'm Aria from digiCloud Solutions.\n\n"
            "How can I help you today?\n\n"
            "📞 You can also reach us directly:\n"
            "India: +91 8889123457\n"
            "Email: sales@digicloudsolns.com",
            {}
        )
    
    system = ARIA_SYSTEM_PROMPT
    if name:
        system += f"\n\nThe customer's name is: {name}"
    system += f"\n\nCustomer's WhatsApp number: {phone}"
    system += """

After your response, on a NEW LINE add: <lead>JSON</lead>
where JSON = {"name": null, "email": null, "topic": null, "intent": "browsing|interested|hot|support"}
Only populate fields you learned in THIS message. null if unknown.
Intent: hot = wants a demo/callback, interested = asking qualifying questions, browsing = general info, support = existing customer.
"""

    messages = [{"role": "system", "content": system}]
    for m in history[-16:]:
        messages.append({"role": m["role"], "content": m["content"]})
    messages.append({"role": "user", "content": message})

    response = await client.chat.completions.create(
        model="gpt-4o",
        messages=messages,
        max_tokens=400,
        temperature=0.7,
    )

    full = response.choices[0].message.content or ""

    # Extract lead data
    import re
    lead_update = {}
    lead_match = re.search(r'<lead>(.*?)</lead>', full, re.DOTALL)
    reply = re.sub(r'\s*<lead>.*?</lead>', '', full, flags=re.DOTALL).strip()

    if lead_match:
        try:
            ld = json.loads(lead_match.group(1))
            lead_update = {k: v for k, v in ld.items() if v is not None}
        except Exception:
            pass

    return reply, lead_update


# ── WhatsApp API ───────────────────────────────────────────────────────────────
async def send_wa_message(to: str, text: str):
    """Send a text message via Meta WhatsApp Cloud API."""
    if not WA_TOKEN or not WA_PHONE_NUMBER_ID:
        log.warning("WhatsApp not configured", to=to, text=text[:50])
        return

    url = f"https://graph.facebook.com/v19.0/{WA_PHONE_NUMBER_ID}/messages"
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"},
            json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}},
        )
        if resp.status_code == 200:
            log.info("WhatsApp sent", to=to)
        else:
            log.error("WhatsApp send error", status=resp.status_code, body=resp.text[:200])


async def send_lead_alert(lead: dict, phone: str):
    """Email the sales team when a hot lead is detected."""
    if not SENDGRID_API_KEY:
        log.info("HOT LEAD (no email configured)", lead=lead, phone=phone)
        return

    score_label = "HOT 🔥" if lead.get("intent") == "hot" else ("WARM 🌡" if lead.get("intent") == "interested" else "WARM")
    body = f"""WhatsApp Lead from Aria — {score_label}

Phone: {phone}
Name: {lead.get('name', 'Unknown')}
Email: {lead.get('email', 'Not provided')}
Topic: {lead.get('topic', 'Unknown')}
Intent: {lead.get('intent', 'Unknown')}
Time: {datetime.utcnow().isoformat()} UTC

Reply to this lead within 1 business day.
"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                "https://api.sendgrid.com/v3/mail/send",
                headers={"Authorization": f"Bearer {SENDGRID_API_KEY}", "Content-Type": "application/json"},
                json={
                    "personalizations": [{"to": [{"email": LEAD_NOTIFY_EMAIL}]}],
                    "from": {"email": "aria@digicloudsolns.com", "name": "Aria Lead Alert"},
                    "subject": f"[Aria WA Lead] {score_label} — {lead.get('name', phone)}",
                    "content": [{"type": "text/plain", "value": body}],
                },
            )
        log.info("Lead alert sent", intent=lead.get("intent"))
    except Exception as e:
        log.error("Lead alert failed", error=str(e))


# ── Lead storage ──────────────────────────────────────────────────────────────
# Leads are appended to a JSONL file (one JSON object per line) as the durable
# record. This happens BEFORE the email notification so a SendGrid outage, a bad
# API key, or a restart can never lose a prospect's details. The email in
# send_lead_alert remains the notification path and is unchanged.
LEADS_FILE = Path(os.getenv("LEADS_DIR", os.getenv("KNOWLEDGE_DIR", "./knowledge"))) / "leads.jsonl"

_leads_lock = asyncio.Lock()


def _append_lead_sync(record: dict) -> None:
    """Blocking append. Runs in a worker thread so the event loop is not stalled."""
    LEADS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LEADS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


async def store_lead(lead: dict, phone: str = "") -> bool:
    """
    Append one lead to LEADS_FILE. Returns True on success.

    Never raises: a storage failure must not break the customer's conversation.
    The lock serialises concurrent writes so lines cannot interleave.
    """
    record = {
        "ts": datetime.utcnow().isoformat() + "Z",
        "name": lead.get("name", ""),
        # `phone` may be a routing placeholder such as "web" for website leads;
        # only fall back to it when it is an actual number.
        "phone": lead.get("phone", "") or (phone if str(phone).strip().lstrip("+").isdigit() else ""),
        "email": lead.get("email", ""),
        "source": lead.get("source", "unknown"),
        "topic": lead.get("topic", ""),
        "intent": lead.get("intent", ""),
        "session_id": lead.get("session_id", ""),
    }
    try:
        async with _leads_lock:
            await asyncio.to_thread(_append_lead_sync, record)
        log.info("Lead stored", file=str(LEADS_FILE), source=record["source"])
        return True
    except Exception as e:
        # Log loudly with the full record so the lead is at least recoverable
        # from the service logs if the file could not be written.
        log.error("Lead storage FAILED - lead recorded in log only",
                  error=str(e), lead=record)
        return False


async def capture_lead(lead: dict, phone: str = "") -> None:
    """
    Persist a lead, then notify the sales team.

    Storage first, email second: the file is the record of truth and the email
    is best-effort. Neither step may raise - this runs as a background task, and
    an escaping exception would be an unhandled error with the lead already
    acknowledged to the customer.
    """
    await store_lead(lead, phone)
    try:
        await send_lead_alert(lead, phone or lead.get("phone", "web"))
    except Exception as e:
        # The lead is already safely on disk, so this is a notification problem,
        # not a data-loss one. Log it and move on.
        log.error("Lead notification failed (lead is stored)", error=str(e))


# ── FastAPI app ────────────────────────────────────────────────────────────────
app = FastAPI(title="Aria WhatsApp Agent — digiCloud Solutions", version="1.0.0")

app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
async def health():
    return {"status": "ok", "service": "aria-whatsapp", "time": datetime.utcnow().isoformat()}

@app.post("/api/v1/chat")
async def web_chat(body: dict, background: BackgroundTasks):
    """
    Website chat turn.

    Returns {reply, suggestions, escalate}. The widget renders whatever it is
    given, so all conversation logic lives here and is shared with any future
    channel. Every failure path still returns a usable reply — the caller must
    never see an exception.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid request body")

    session_id = str(body.get("session_id") or "")[:128]
    message = str(body.get("message") or "").strip()[:MAX_MESSAGE_LEN]
    history = body.get("history")
    if not isinstance(history, list):
        history = []

    if not message:
        raise HTTPException(status_code=400, detail="message is required")

    # 1. The customer typed their details into the chat. Answer with the
    #    confirmation and hand the lead off without troubling the model.
    lead = extract_contact_details(message)
    if lead:
        lead = {**lead, "intent": "hot", "topic": "Website chat", "source": "web_chat"}
        lead["session_id"] = session_id
        background.add_task(capture_lead, lead, lead.get("phone", "web"))
        log.info("Lead captured from chat", session=session_id, fields=sorted(lead))
        return {
            "reply": LEAD_THANKS,
            "suggestions": LEAD_SUGGESTIONS,
            "escalate": False,
        }

    # 2. Ordinary turn: ask Aria.
    try:
        reply, _ = await get_aria_reply(message, history, "web_" + session_id, "")
    except Exception as e:
        # get_aria_reply already handles provider errors internally; this is the
        # last line of defence so a bug there cannot surface as a 500.
        log.error("Chat turn failed", session=session_id, error=str(e))
        return {
            "reply": CONTACT_SCRIPT,
            "suggestions": CONTACT_SUGGESTIONS,
            "escalate": True,
        }

    reply = (reply or "").strip()

    # 3. Aria signals escalation with <escalate/>. Strip the marker and swap in
    #    the scripted contact details so the numbers are never hallucinated.
    escalate = bool(ESCALATE_RE.search(reply))
    if escalate:
        reply = ESCALATE_RE.sub("", reply).strip()
        return {
            "reply": CONTACT_SCRIPT,
            "suggestions": CONTACT_SUGGESTIONS,
            "escalate": True,
        }

    if not reply:
        # Model returned nothing usable — fall back rather than show a blank.
        log.warning("Empty reply from provider", session=session_id)
        return {
            "reply": CONTACT_SCRIPT,
            "suggestions": CONTACT_SUGGESTIONS,
            "escalate": True,
        }

    return {
        "reply": reply,
        "suggestions": DEFAULT_SUGGESTIONS,
        "escalate": False,
    }


@app.post("/api/v1/lead")
async def web_lead(body: dict, request: Request, background: BackgroundTasks):
    """
    Lead submitted from the website contact form.

    Validated and rate-limited per client; no auth, since any key shipped in
    page source would be public anyway.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid request body")

    client_ip = (request.client.host if request.client else "") or "unknown"
    session_id = str(body.get("session_id") or "")[:128]
    if not _allow_lead(session_id or client_ip):
        raise HTTPException(status_code=429, detail="Too many submissions. Please try again shortly.")

    name = str(body.get("name") or "").strip()[:MAX_FIELD_LEN]
    phone = _clean_phone(str(body.get("phone") or "").strip())[:MAX_FIELD_LEN]
    email = str(body.get("email") or "").strip()[:MAX_FIELD_LEN]

    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    if email and not _EMAIL_RE.fullmatch(email):
        raise HTTPException(status_code=400, detail="email is not valid")
    if phone and not (9 <= len(re.sub(r"\D", "", phone)) <= 15):
        raise HTTPException(status_code=400, detail="phone is not valid")
    if not phone and not email:
        raise HTTPException(status_code=400, detail="a phone number or email is required")

    lead = {
        "name": name,
        "phone": phone,
        "email": email,
        "intent": "hot",
        "topic": "Website contact form",
        "source": "web_form",
    }
    lead["session_id"] = session_id
    background.add_task(capture_lead, lead, phone or "web")
    log.info("Lead captured from form", session=session_id, has_phone=bool(phone), has_email=bool(email))

    return {"status": "ok", "message": LEAD_THANKS}


@app.get("/api/v1/leads")
async def list_leads(limit: int = 100, offset: int = 0, source: str = ""):
    """
    Read back stored leads, newest first.

    Operational endpoint for the sales team, not for the public widget. It reads
    the JSONL file directly, so it works even when SendGrid was never configured.

      curl "http://localhost:8000/api/v1/leads"
      curl "http://localhost:8000/api/v1/leads?limit=20&source=web_form"

    NOTE: this returns personal data and has no authentication. Keep it on an
    internal network, or put auth in front of it before exposing this service
    publicly.
    """
    limit = max(1, min(int(limit or 100), 1000))
    offset = max(0, int(offset or 0))

    if not LEADS_FILE.exists():
        return {"total": 0, "count": 0, "leads": [], "file": str(LEADS_FILE)}

    try:
        rows = []
        with open(LEADS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    # One corrupt line must not break the whole listing.
                    log.warning("Skipping malformed line in leads file")
    except Exception as e:
        log.error("Could not read leads file", error=str(e))
        raise HTTPException(status_code=500, detail="Could not read the leads file")

    if source:
        rows = [r for r in rows if r.get("source") == source]

    rows.reverse()  # newest first
    page = rows[offset:offset + limit]
    return {"total": len(rows), "count": len(page), "offset": offset,
            "file": str(LEADS_FILE), "leads": page}


@app.get("/api/v1/leads.csv")
async def leads_csv():
    """Download every stored lead as CSV, for a spreadsheet or CRM import."""
    if not LEADS_FILE.exists():
        return Response(content="ts,name,phone,email,source,topic,intent,session_id\n",
                        media_type="text/csv")

    buf = io.StringIO()
    writer = csv.DictWriter(
        buf,
        fieldnames=["ts", "name", "phone", "email", "source", "topic", "intent", "session_id"],
        extrasaction="ignore",
    )
    writer.writeheader()
    try:
        with open(LEADS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    writer.writerow(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        log.error("Could not build leads CSV", error=str(e))
        raise HTTPException(status_code=500, detail="Could not read the leads file")

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="aria-leads.csv"'},
    )


@app.get("/wa/webhook")
async def verify_webhook(request: Request):
    """Meta webhook verification (called once when you set up the webhook)."""
    params = dict(request.query_params)
    mode      = params.get("hub.mode")
    token     = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode == "subscribe" and token == WA_WEBHOOK_SECRET:
        log.info("WhatsApp webhook verified")
        return Response(content=challenge, media_type="text/plain")

    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/wa/webhook")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    """
    Receive inbound WhatsApp messages from Meta.
    Always returns 200 immediately — processing happens in background.
    """
    # Signature verification
    body_bytes = await request.body()
    sig = request.headers.get("x-hub-signature-256", "")
    if WA_WEBHOOK_SECRET and sig:
        expected = "sha256=" + hmac.new(
            WA_WEBHOOK_SECRET.encode(), body_bytes, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        body = json.loads(body_bytes)
    except Exception:
        return {"status": "ok"}

    # Process in background so Meta doesn't timeout
    background_tasks.add_task(process_inbound, body)
    return {"status": "ok"}


async def process_inbound(body: dict):
    """Process a single inbound WhatsApp message through Aria."""
    try:
        entry = body.get("entry", [{}])[0]
        changes = entry.get("changes", [{}])[0]
        value = changes.get("value", {})
        messages = value.get("messages", [])

        if not messages:
            return  # Could be a status update, not a message

        for message in messages:
            from_phone = message.get("from", "")
            msg_type = message.get("type", "")

            # Extract text from different message types
            if msg_type == "text":
                text = message.get("text", {}).get("body", "").strip()
            elif msg_type == "button":
                text = message.get("button", {}).get("payload", "")
            elif msg_type == "interactive":
                interactive = message.get("interactive", {})
                reply = interactive.get("list_reply") or interactive.get("button_reply", {})
                text = reply.get("title", "") if reply else ""
            else:
                # Audio, image, document — acknowledge gracefully
                await send_wa_message(from_phone,
                    "Thanks for reaching out! I can only read text messages right now.\n\n"
                    "Please type your question and I'll help you right away. 😊"
                )
                continue

            if not text:
                continue

            # Get display name
            contacts = value.get("contacts", [{}])
            display_name = contacts[0].get("profile", {}).get("name", "") if contacts else ""

            log.info("WA message received", from_phone=from_phone, text=text[:60], name=display_name)

            # Load session
            session = await get_session(from_phone)
            history = session.get("history", [])
            lead = session.get("lead", {})

            # If new conversation, send a greeting first
            if not history:
                greeting = (
                    f"Hello{' ' + display_name if display_name else ''}! 👋\n\n"
                    "I'm *Aria*, digiCloud's AI assistant.\n\n"
                    "I can help you with questions about our Salesforce services, "
                    "implementation, integration, pricing, or client references.\n\n"
                    "What would you like to know? 😊"
                )
                await send_wa_message(from_phone, greeting)
                history.append({"role": "assistant", "content": greeting})
                # Now process the actual message too if it's not just "hi"
                if len(text) < 4:
                    await save_session(from_phone, {"history": history, "lead": lead})
                    continue

            # Get Aria's response
            reply, lead_update = await get_aria_reply(text, history, from_phone, display_name)

            # Update history
            history.append({"role": "user", "content": text})
            history.append({"role": "assistant", "content": reply})

            # Update lead data
            if display_name and not lead.get("name"):
                lead_update["name"] = display_name
            lead.update({k: v for k, v in lead_update.items() if v})
            lead["phone"] = from_phone

            # Save session
            await save_session(from_phone, {"history": history[-40:], "lead": lead})

            # Send reply
            await send_wa_message(from_phone, reply)

            # Alert sales team on hot leads
            if lead.get("intent") == "hot":
                await capture_lead(lead, from_phone)

    except Exception as e:
        log.error("Error processing WhatsApp message", error=str(e))


# ── Run ────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("aria_whatsapp_backend:app", host="0.0.0.0", port=8000, reload=False)

"""
══════════════════════════════════════════════════════════════════════════════
DEPLOYMENT GUIDE
══════════════════════════════════════════════════════════════════════════════

1. LOCAL DEVELOPMENT
   ------------------
   pip install fastapi uvicorn openai redis httpx python-dotenv structlog
   cp .env.example .env   # fill in OPENAI_API_KEY at minimum
   uvicorn aria_whatsapp_backend:app --reload --port 8000

2. EXPOSE PUBLICLY FOR META WEBHOOK (dev)
   -----------------------------------------
   ngrok http 8000
   # Use the https://xxxx.ngrok.io URL for Meta webhook setup

3. CONNECT TO META
   -----------------
   a. Go to https://developers.facebook.com → Your App → WhatsApp → Configuration
   b. Webhook URL: https://your-domain.com/wa/webhook
   c. Verify Token: your WA_WEBHOOK_SECRET value from .env
   d. Subscribe to: messages
   e. Send a test WhatsApp message to your business number

4. PRODUCTION DEPLOYMENT
   ----------------------
   OPTION A — Railway (easiest):
     - Connect GitHub repo
     - Add environment variables
     - Auto-deploys on push

   OPTION B — Docker:
     docker build -t aria-wa .
     docker run -p 8000:8000 --env-file .env aria-wa

   OPTION C — AWS ECS Fargate:
     - Build Docker image → push to ECR
     - Create ECS task with Fargate
     - Add HTTPS via ALB + ACM certificate

5. CONNECT WEBSITE CHAT TO SAME BACKEND
   ----------------------------------------
   The website HTML page sends chat through a REST API.
   Add this endpoint to the FastAPI app:

     @app.post("/api/chat")
     async def web_chat(body: dict):
         session_id = body.get("session_id")
         message = body.get("message")
         history = body.get("history", [])
         reply, _ = await get_aria_reply(message, history, "web_" + session_id, "")
         return {"reply": reply}

   Then in the website HTML, change getAriaResponse() to:
     async function getAriaResponse(msg, history) {
       const res = await fetch('https://your-backend.com/api/chat', {
         method: 'POST',
         headers: { 'Content-Type': 'application/json' },
         body: JSON.stringify({ session_id: SESSION_ID, message: msg, history })
       });
       const data = await res.json();
       return { text: data.reply, suggestions: [] };
     }

6. ENVIRONMENT VARIABLES (.env)
   --------------------------------
   OPENAI_API_KEY=sk-...                   # Required for real AI
   WA_TOKEN=EAAxxxxxxx                     # From Meta WhatsApp setup
   WA_PHONE_NUMBER_ID=1234567890          # Your WhatsApp number ID
   WA_WEBHOOK_SECRET=your-verify-token    # Any string you choose
   LEAD_NOTIFY_EMAIL=sales@digicloudsolns.com
   SENDGRID_API_KEY=SG.xxxxx              # Optional, for lead alerts
   REDIS_URL=redis://localhost:6379       # Optional, for persistent sessions
══════════════════════════════════════════════════════════════════════════════
"""
