"""Search engine and AI discovery for MyNyumba.

- /robots.txt   tells crawlers (Google, Bing and AI bots) what they may read
- /sitemap.xml  lists every public page, including each active listing and county
- /llms.txt     a plain-text summary of the site for AI assistants
- page_meta()   gives each page its own title, description, canonical URL, share
                image and structured data (JSON-LD), plus a server-rendered copy of
                the page's main content. Crawlers that don't run JavaScript (most AI
                bots) read that copy; the app replaces it as soon as it loads.
"""
import json, os, re, time, threading
from datetime import datetime, timezone
from html import escape
from flask import Response, request

SITE_URL   = os.getenv("SITE_URL", "https://www.mynyumbahomes.co.ke").rstrip("/")
SITE_NAME  = "My Nyumba Homes"
PHONE      = os.getenv("BUSINESS_PHONE", "+254118464120")
EMAIL      = os.getenv("BUSINESS_EMAIL", "")
DEFAULT_DESC = ("Rental houses in all 47 counties in Kenya. See photos, rent and amenities for free, "
                "then pay Ksh 500 by M-Pesa to get the landlord's number.")
OG_IMAGE   = f"{SITE_URL}/static/img/brand/og-image.png"
LOGO       = f"{SITE_URL}/static/img/brand/icon-512.png"

TYPE_LABEL = {
    "bedsitter": "Bedsitter", "studio": "Studio", "1_bedroom": "1 bedroom", "2_bedroom": "2 bedroom",
    "3_bedroom": "3 bedroom", "4_bedroom": "4 bedroom", "bungalow": "Bungalow",
    "maisonette": "Maisonette", "townhouse": "Townhouse", "apartment": "Apartment",
}
AMENITY_LABEL = [
    ("has_water", "Water"), ("has_borehole", "Borehole"), ("has_security", "Security"),
    ("has_cctv", "CCTV"), ("has_parking", "Parking"), ("has_wifi", "WiFi"),
    ("has_electricity_token", "Token electricity"), ("has_generator", "Generator"),
    ("is_furnished", "Furnished"), ("has_dsq", "DSQ"), ("has_garbage", "Garbage collection"),
    ("has_caretaker", "Caretaker"), ("has_gym", "Gym"), ("has_pool", "Swimming pool"),
    ("has_playground", "Playground"), ("is_pet_friendly", "Pets allowed"), ("has_balcony", "Balcony"),
    ("has_lift", "Lift"), ("near_school", "Near a school"), ("near_hospital", "Near a hospital"),
    ("near_market", "Near a market"), ("near_matatu", "Near a matatu stage"),
]
FAQ = [
    ("How much does it cost to use MyNyumba?",
     "Browsing is free. You see the photos, rent, deposit and amenities of every house without paying. "
     "To get a landlord's phone number, WhatsApp and exact address you pay Ksh 500 by M-Pesa, once per house."),
    ("How do I pay?",
     "Tap the unlock button on a house and an M-Pesa prompt is sent to your phone. Enter your PIN and the "
     f"landlord's details show up straight away. If the prompt doesn't arrive you can send Ksh 500 to {PHONE} "
     "and enter the M-Pesa code."),
    ("Is there an agent?",
     "No. You deal with the landlord or caretaker directly and book the viewing yourself."),
    ("What if the house is already taken?",
     "Report it within 7 days of paying with the \"Already taken or wrong number?\" link and we refund the "
     "Ksh 500 or unlock another house for free."),
    ("Can landlords list for free?",
     "Yes. Listing a house is free. Landlords add photos, a short video and what's included, and tenants call them directly."),
]
PRIVATE_PATHS = ("/dashboard", "/admin", "/unlocks", "/profile", "/login", "/register")
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

# Small time-based cache so crawlers hitting the sitemap or listing pages don't hammer the DB
_cache, _cache_lock = {}, threading.Lock()
def _cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now + ttl, val)
        if len(_cache) > 2000:
            for k in [k for k, v in _cache.items() if v[0] <= now]:
                _cache.pop(k, None)
    return val


def _ksh(n):
    try: return f"Ksh {int(n):,}"
    except Exception: return ""

def _iso(dt):
    if not dt: return None
    if isinstance(dt, str): return dt[:10]
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")

def _ld(obj):
    # "</" inside JSON would close the <script> tag early
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

def _org():
    org = {
        "@type": "Organization", "@id": f"{SITE_URL}/#org", "name": SITE_NAME,
        "alternateName": ["MyNyumba", "My Nyumba"], "url": SITE_URL + "/", "logo": LOGO,
        "description": DEFAULT_DESC, "areaServed": {"@type": "Country", "name": "Kenya"},
        "contactPoint": {"@type": "ContactPoint", "telephone": PHONE, "contactType": "customer support",
                         "areaServed": "KE", "availableLanguage": ["English", "Swahili"]},
    }
    if EMAIL: org["email"] = EMAIL
    return org

def _website():
    return {
        "@type": "WebSite", "@id": f"{SITE_URL}/#website", "url": SITE_URL + "/", "name": SITE_NAME,
        "publisher": {"@id": f"{SITE_URL}/#org"}, "inLanguage": "en-KE",
        "potentialAction": {"@type": "SearchAction",
                            "target": {"@type": "EntryPoint", "urlTemplate": f"{SITE_URL}/browse?q={{search_term_string}}"},
                            "query-input": "required name=search_term_string"},
    }

def _breadcrumbs(items):
    return {"@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "name": n, "item": u} for i, (n, u) in enumerate(items)]}


def init(app, get_db):
    """Register the crawler routes. get_db is app.get_db."""

    def q(sql, args=()):
        conn = get_db(); cur = conn.cursor()
        try:
            cur.execute(sql, args)
            return cur.fetchall()
        finally:
            conn.close()

    def counties_with_counts():
        return _cached("counties", 600, lambda: q("""
            SELECT c.name, c.slug, COUNT(l.id) AS n, MAX(l.updated_at) AS updated
            FROM counties c LEFT JOIN listings l ON l.county_id=c.id AND l.status='active'
            GROUP BY c.id ORDER BY c.name"""))

    def listing(lid):
        if not UUID_RE.match(lid or ""):
            return None
        def load():
            rows = q("""
                SELECT l.*, c.name AS county_name, c.slug AS county_slug, a.name AS area_name,
                       (SELECT url FROM listing_media WHERE listing_id=l.id AND media_type='photo'
                        ORDER BY sort_order LIMIT 1) AS cover_photo
                FROM listings l JOIN counties c ON c.id=l.county_id LEFT JOIN areas a ON a.id=l.area_id
                WHERE l.id=%s AND l.status='active'""", (lid,))
            return dict(rows[0]) if rows else None
        return _cached(f"listing:{lid}", 300, load)

    def latest(county_slug=None, limit=24):
        def load():
            where, args = "l.status='active'", []
            if county_slug:
                where += " AND c.slug=%s"; args.append(county_slug)
            return q(f"""
                SELECT l.id, l.title, l.property_type, l.monthly_rent, c.name AS county_name, a.name AS area_name
                FROM listings l JOIN counties c ON c.id=l.county_id LEFT JOIN areas a ON a.id=l.area_id
                WHERE {where} ORDER BY l.is_featured DESC, l.created_at DESC LIMIT %s""", args + [limit])
        return _cached(f"latest:{county_slug}:{limit}", 300, load)

    # ── robots.txt ──────────────────────────────────────────────────────────
    @app.route("/robots.txt")
    def robots_txt():
        private = "\n".join(f"Disallow: {p}" for p in ("/api/",) + PRIVATE_PATHS)
        # AI crawlers named explicitly so it's clear they're welcome on public pages
        ai_bots = ["GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-User", "Claude-SearchBot",
                   "anthropic-ai", "PerplexityBot", "Perplexity-User", "Google-Extended", "Applebot-Extended",
                   "Bingbot", "CCBot", "meta-externalagent", "Amazonbot", "DuckAssistBot", "cohere-ai"]
        body = "\n".join([
            "# My Nyumba Homes: rental houses across Kenya",
            "User-agent: *", "Allow: /", private, "",
            *[f"User-agent: {b}\nAllow: /\n{private}\n" for b in ai_bots],
            f"Sitemap: {SITE_URL}/sitemap.xml", "",
        ])
        return Response(body, mimetype="text/plain", headers={"Cache-Control": "public, max-age=3600"})

    # ── sitemap.xml ─────────────────────────────────────────────────────────
    @app.route("/sitemap.xml")
    def sitemap_xml():
        def build():
            urls = [(f"{SITE_URL}/", None, "daily", "1.0"),
                    (f"{SITE_URL}/browse", None, "daily", "0.9"),
                    (f"{SITE_URL}/counties", None, "weekly", "0.8"),
                    (f"{SITE_URL}/terms", None, "yearly", "0.2"),
                    (f"{SITE_URL}/privacy", None, "yearly", "0.2")]
            for c in counties_with_counts():
                if c["n"]:
                    urls.append((f"{SITE_URL}/browse?county={c['slug']}", _iso(c["updated"]), "daily", "0.8"))
            for r in q("SELECT id, updated_at FROM listings WHERE status='active' ORDER BY updated_at DESC LIMIT 45000"):
                urls.append((f"{SITE_URL}/listing/{r['id']}", _iso(r["updated_at"]), "weekly", "0.7"))
            out = ['<?xml version="1.0" encoding="UTF-8"?>',
                   '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
            for loc, mod, freq, pri in urls:
                out.append(f"<url><loc>{escape(loc)}</loc>" + (f"<lastmod>{mod}</lastmod>" if mod else "")
                           + f"<changefreq>{freq}</changefreq><priority>{pri}</priority></url>")
            out.append("</urlset>")
            return "\n".join(out)
        return Response(_cached("sitemap", 900, build), mimetype="application/xml",
                        headers={"Cache-Control": "public, max-age=900"})

    # ── llms.txt ────────────────────────────────────────────────────────────
    @app.route("/llms.txt")
    def llms_txt():
        def build():
            counties = [c for c in counties_with_counts() if c["n"]]
            lines = [
                f"# {SITE_NAME} (MyNyumba)", "",
                f"> {SITE_NAME} is a Kenyan website for finding houses to rent in all 47 counties. Tenants browse "
                "photos, rent, deposit and amenities for free, then pay Ksh 500 by M-Pesa to get a landlord's phone "
                "number, WhatsApp and exact address. There are no agents. Landlords list houses for free.", "",
                f"Website: {SITE_URL}", f"Customer support (WhatsApp/phone): {PHONE}", "",
                "## How it works", "",
                *[f"- **{qq}** {a}" for qq, a in FAQ], "",
                "## Main pages", "",
                f"- [Browse all rental houses]({SITE_URL}/browse): search by county, estate, rent, house type and amenities",
                f"- [Houses by county]({SITE_URL}/counties): all 47 counties",
                f"- [Terms]({SITE_URL}/terms) and [Privacy]({SITE_URL}/privacy)", "",
                "## House types", "", ", ".join(TYPE_LABEL.values()), "",
            ]
            if counties:
                lines += ["## Counties with houses listed now", ""]
                lines += [f"- [{c['name']}]({SITE_URL}/browse?county={c['slug']}): {c['n']} house{'s' if c['n'] != 1 else ''}"
                          for c in counties]
                lines.append("")
            lines += ["## Optional", "",
                      f"- [Sitemap]({SITE_URL}/sitemap.xml): every public page and listing", ""]
            return "\n".join(lines)
        return Response(_cached("llms", 900, build), mimetype="text/plain",
                        headers={"Cache-Control": "public, max-age=900"})

    # ── Per-page meta + server-rendered content ─────────────────────────────
    def page_meta(path, args):
        m = _page_meta(path, args)
        m["jsonld_html"] = _ld({"@context": "https://schema.org", "@graph": m.pop("jsonld")})
        return m

    def _page_meta(path, args):
        path = "/" + path.strip("/") if path.strip("/") else "/"
        m = {"title": "MyNyumba: rental houses across Kenya", "description": DEFAULT_DESC,
             "canonical": SITE_URL + ("/" if path == "/" else path), "image": OG_IMAGE,
             "og_type": "website", "robots": "index, follow, max-image-preview:large",
             "jsonld": [_org(), _website()], "ssr": ""}

        if path.startswith(PRIVATE_PATHS):
            m["robots"] = "noindex, nofollow"
            return m

        try:
            if path == "/":
                m["jsonld"].append({"@type": "FAQPage", "mainEntity": [
                    {"@type": "Question", "name": qq, "acceptedAnswer": {"@type": "Answer", "text": a}} for qq, a in FAQ]})
                items = latest(limit=12)
                m["ssr"] = (
                    "<h1>Find a house to rent, anywhere in Kenya</h1>"
                    "<p>Look through photos, rent and what's included for free. When you find the one, pay Ksh 500 by "
                    "M-Pesa to get the landlord's number. No agent in the middle.</p>"
                    + _list_html("New this week", items)
                    + "<h2>How MyNyumba works</h2><dl>"
                    + "".join(f"<dt>{escape(qq)}</dt><dd>{escape(a)}</dd>" for qq, a in FAQ) + "</dl>"
                    + _county_links_html(counties_with_counts()))

            elif path == "/browse":
                slug = (args.get("county") or "").strip().lower()
                county = next((c for c in counties_with_counts() if c["slug"] == slug), None) if slug else None
                if county:
                    m["title"] = f"Houses for rent in {county['name']} County | MyNyumba"
                    m["description"] = (f"{county['n']} rental house{'s' if county['n'] != 1 else ''} in {county['name']} "
                                        "County: bedsitters, 1 and 2 bedrooms and more. See photos and rent for free.")
                    m["canonical"] = f"{SITE_URL}/browse?county={county['slug']}"
                    m["jsonld"].append(_breadcrumbs([("Home", SITE_URL + "/"), ("Counties", f"{SITE_URL}/counties"),
                                                     (county["name"], m["canonical"])]))
                    items = latest(county["slug"], 30)
                    m["ssr"] = (f"<h1>Houses for rent in {escape(county['name'])} County</h1>"
                                + _list_html(None, items, f"No houses listed in {county['name']} right now."))
                else:
                    m["title"] = "Browse rental houses in Kenya | MyNyumba"
                    m["description"] = "Search rental houses across Kenya by county, estate, rent, house type and amenities."
                    m["canonical"] = f"{SITE_URL}/browse"
                    if any(args.get(k) for k in args):   # filtered/search URLs: don't index every combination
                        m["robots"] = "noindex, follow"
                    m["ssr"] = "<h1>Rental houses in Kenya</h1>" + _list_html(None, latest(limit=30))

            elif path == "/counties":
                m["title"] = "Rental houses by county in Kenya | MyNyumba"
                m["description"] = "Find houses to rent in all 47 counties in Kenya, from Nairobi and Mombasa to Kisumu and Nakuru."
                m["ssr"] = "<h1>Houses for rent by county</h1>" + _county_links_html(counties_with_counts(), all_=True)

            elif path == "/terms":
                m["title"] = "Terms of use | MyNyumba"
            elif path == "/privacy":
                m["title"] = "Privacy policy | MyNyumba"

            elif path.startswith("/listing/"):
                lid = path.split("/listing/", 1)[1]
                l = listing(lid)
                if not l:
                    m["robots"] = "noindex, follow"
                    m["title"] = "House not available | MyNyumba"
                    m["status"] = 404   # a real 404 so Google drops let or deleted houses
                    return m
                kind = TYPE_LABEL.get(l["property_type"], "House")
                place = ", ".join(x for x in (l.get("area_name"), f"{l['county_name']} County") if x)
                rent = _ksh(l["monthly_rent"])
                amen = [lbl for col, lbl in AMENITY_LABEL if l.get(col)]
                desc_src = re.sub(r"\s+", " ", l.get("description") or "").strip()
                m["title"] = f"{l['title']}: {kind} for rent in {place} | MyNyumba"
                m["description"] = (f"{kind} in {place} for {rent} a month."
                                    + (f" {', '.join(amen[:5])}." if amen else "")
                                    + (f" {desc_src[:110]}" if desc_src else ""))[:300]
                m["canonical"] = f"{SITE_URL}/listing/{l['id']}"
                m["og_type"] = "article"
                if l.get("cover_photo"):
                    m["image"] = l["cover_photo"]
                accom = {
                    "@type": "Accommodation", "name": l["title"], "description": desc_src[:500] or None,
                    "accommodationCategory": kind,
                    "address": {"@type": "PostalAddress", "addressLocality": l.get("area_name") or l["county_name"],
                                "addressRegion": f"{l['county_name']} County", "addressCountry": "KE"},
                    "amenityFeature": [{"@type": "LocationFeatureSpecification", "name": a, "value": True} for a in amen] or None,
                    "petsAllowed": bool(l.get("is_pet_friendly")),
                    "image": l.get("cover_photo") or None,
                }
                if str(l["property_type"]).endswith("_bedroom"):
                    accom["numberOfBedrooms"] = int(l["property_type"][0])
                m["jsonld"] += [
                    {"@type": "RealEstateListing", "name": l["title"], "url": m["canonical"],
                     "datePosted": _iso(l.get("created_at")), "image": l.get("cover_photo") or None,
                     "about": {k: v for k, v in accom.items() if v is not None},
                     "offers": {"@type": "Offer", "price": int(l["monthly_rent"]), "priceCurrency": "KES",
                                "availability": "https://schema.org/InStock", "businessFunction": "http://purl.org/goodrelations/v1#LeaseOut",
                                "priceSpecification": {"@type": "UnitPriceSpecification", "price": int(l["monthly_rent"]),
                                                       "priceCurrency": "KES", "unitText": "MONTH"}}},
                    _breadcrumbs([("Home", SITE_URL + "/"),
                                  (f"{l['county_name']} County", f"{SITE_URL}/browse?county={l['county_slug']}"),
                                  (l["title"], m["canonical"])]),
                ]
                deposit = l.get("deposit_months")
                m["ssr"] = (
                    f"<h1>{escape(l['title'])}</h1>"
                    f"<p>{escape(kind)} for rent in {escape(place)}. Rent {escape(rent)} a month"
                    + (f", deposit {int(deposit)} month{'s' if int(deposit) != 1 else ''}" if deposit else "") + ".</p>"
                    + (f"<p>{escape(desc_src[:1200])}</p>" if desc_src else "")
                    + (f"<h2>What's included</h2><ul>{''.join(f'<li>{escape(a)}</li>' for a in amen)}</ul>" if amen else "")
                    + "<p>Pay Ksh 500 by M-Pesa to get the landlord's phone number, WhatsApp and exact address.</p>"
                    + f"<p><a href=\"/browse?county={escape(l['county_slug'])}\">More houses in {escape(l['county_name'])} County</a></p>")
        except Exception as e:   # never let SEO extras break the page itself
            print("SEO META ERROR:", e)
        return m

    def _list_html(heading, items, empty="No houses listed right now."):
        h = f"<h2>{escape(heading)}</h2>" if heading else ""
        if not items:
            return h + f"<p>{escape(empty)}</p>"
        lis = "".join(
            f"<li><a href=\"/listing/{r['id']}\">{escape(r['title'])}</a>: "
            f"{escape(TYPE_LABEL.get(r['property_type'], 'House'))} in "
            f"{escape(', '.join(x for x in (r.get('area_name'), r['county_name']) if x))}, {escape(_ksh(r['monthly_rent']))} a month</li>"
            for r in items)
        return h + f"<ul>{lis}</ul>"

    def _county_links_html(counties, all_=False):
        rows = counties if all_ else [c for c in counties if c["n"]]
        if not rows:
            return ""
        lis = "".join(f"<li><a href=\"/browse?county={escape(c['slug'])}\">{escape(c['name'])}</a>"
                      + (f" ({c['n']})" if c["n"] else "") + "</li>" for c in rows)
        return f"<h2>Houses by county</h2><ul>{lis}</ul>"

    # Same content on mynyumba.onrender.com would compete with the real domain
    @app.after_request
    def _noindex_mirror(resp):
        host = (request.host or "").split(":")[0].lower()
        if host.endswith(".onrender.com"):
            resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    return page_meta
