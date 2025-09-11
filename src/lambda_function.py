import json, os, urllib.parse, urllib.request, ssl, smtplib
from datetime import datetime
import boto3
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import urlencode
import requests
from datetime import datetime

# ====== CONFIG ======
REGION = os.getenv("AWS_REGION", "ap-southeast-4")
S3_BUCKET = os.getenv("S3_BUCKET")
S3_KEY = os.getenv("S3_KEY")
SECRETS_ARN = os.getenv("SECRETS_ARN")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.purelymail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
DATE_RESTRICT_DAYS = 40
SMTP_USER = "mashaal.ahmed@sofmore.com.au"
SMTP_PASS = os.getenv("SMTP_PASS")
EMAIL_TO = "pepsparks@gmail.com"
EMAIL_FROM = os.getenv("EMAIL_FROM") or SMTP_USER


# Queries to run (tune to taste)
QUERIES = [
    '"king seiko vanac" (5626-7250 OR "5626 7250")',
    '"KS" (5626-7250 OR "5626 7250")',
    '"Breitling A47330"'
    '"Seiko Advan" (7039-7020 OR "7039 7020")'
]
NUM_PER_QUERY = 10   # API returns up to 10 per call
SAFE_SEARCH = "off"  # 'off'|'medium'|'high'

# Optional filters
SITE_WHITELIST = []  # e.g. ["ebay.com", "page.auctions.yahoo.co.jp"]
SITE_BLACKLIST = ["pinterest.", "aliexpress.", "tumblr."]

# ====== CLIENTS ======
s3 = boto3.client("s3", region_name=REGION)
ses = boto3.client("ses", region_name=REGION)
secrets = boto3.client("secretsmanager", region_name=REGION)

SERVICES_REGION = os.getenv("SERVICES_REGION") or os.getenv("AWS_REGION")

# ====== HELPERS ======
def get_secrets():
    resp = secrets.get_secret_value(SecretId=SECRETS_ARN)
    payload = resp.get("SecretString") or "{}"
    return json.loads(payload)

def http_get_json(url, timeout=20):
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(url, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8"))

def normalize_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        q = [(k, v) for (k, v) in q if k.lower() not in {
            "utm_source","utm_medium","utm_campaign","utm_term","utm_content","fbclid","gclid"}]
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                        urllib.parse.urlencode(q), parts.fragment))
    except Exception:
        return url

def load_cache():
    try:
        obj = s3.get_object(Bucket=S3_BUCKET, Key=S3_KEY)
        return json.loads(obj["Body"].read().decode("utf-8"))
    except s3.exceptions.NoSuchKey:
        return {"seen": []}
    except Exception:
        return {"seen": []}

def save_cache(cache):
    s3.put_object(Bucket=S3_BUCKET, Key=S3_KEY,
                  Body=json.dumps(cache, indent=2).encode("utf-8"),
                  ContentType="application/json")

def domain(url):
    try:
        return urllib.parse.urlsplit(url).netloc.lower()
    except Exception:
        return ""

def google_image_search(api_key, cx, query, site_domain=None):
    q = query if not site_domain else f'{query} site:{site_domain}'
    params = {
        "key": api_key,
        "cx": cx,
        "q": q,
        "searchType": "image",
        "num": str(NUM_PER_QUERY),
        "safe": SAFE_SEARCH,
    }
    if DATE_RESTRICT_DAYS > 0:
        params["dateRestrict"] = f'd{DATE_RESTRICT_DAYS}'  # e.g. d7, d30
    url = "https://www.googleapis.com/customsearch/v1?" + urllib.parse.urlencode(params)
    data = http_get_json(url)
    return data.get("items", []) or []

def filtered(items):
    out = []
    for it in items:
        link = normalize_url(it.get("link") or "")
        ctx = (it.get("image", {}) or {}).get("contextLink") or it.get("imageContextLink") or link
        d = domain(ctx or link)
        if SITE_WHITELIST and not any(d.endswith(s) or s in d for s in SITE_WHITELIST):
            continue
        if SITE_BLACKLIST and any(s in d for s in SITE_BLACKLIST):
            continue
        it["_norm_link"] = link
        it["_ctx"] = ctx
        it["_domain"] = d
        out.append(it)
    return out

def dedupe_new(items, seen_set):
    new = []
    for it in items:
        key = it["_norm_link"] or it["_ctx"]
        if key and key not in seen_set:
            new.append(it)
            seen_set.add(key)
    return new

def build_html_digest(new_items_by_query):
    total = sum(len(v) for v in new_items_by_query.values())
    if total == 0:
        return None, None
    subject = f"[Image Alert] {total} new result(s) — {datetime.utcnow().strftime('%Y-%m-%d')}"
    parts = [f"<h2>{subject}</h2>"]
    for q, items in new_items_by_query.items():
        if not items: 
            continue
        parts.append(f"<h3>Query: <code>{q}</code></h3><ul>")
        for it in items:
            title = it.get("title", "(no title)")
            ctx = it["_ctx"]; link = it["_norm_link"]
            thumb = (it.get("image", {}) or {}).get("thumbnailLink")
            li = f'<li><a href="{ctx}">{title}</a> — <small>{it["_domain"]}</small>'
            if thumb:
                li += f'<br><a href="{ctx}"><img src="{thumb}" alt="thumb" style="max-height:120px;"></a>'
            li += f'<br><a href="{link}">Direct image</a></li>'
            parts.append(li)
        parts.append("</ul>")
    return subject, "\n".join(parts)

def send_email(subject, html):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = EMAIL_FROM
    msg["To"] = EMAIL_TO
    msg.attach(MIMEText(html, "html"))
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context) as server:
        server.login(SMTP_USER, SMTP_PASS)
        server.sendmail(EMAIL_FROM, [EMAIL_TO], msg.as_string())

# ====== LAMBDA HANDLER ======
def lambda_handler(event, context):
    secret = get_secrets()
    api_key = secret["GOOGLE_API_KEY"]
    cx = secret["GOOGLE_CX"]

    cache = load_cache()
    seen = set(cache.get("seen", []))

    new_items_by_query = {}
    for q in QUERIES:
        items = []
        if SITE_WHITELIST:
            for s in SITE_WHITELIST:
                items.extend(google_image_search(api_key, cx, q, site_domain=s))
        else:
            items.extend(google_image_search(api_key, cx, q))
        items = filtered(items)
        fresh = dedupe_new(items, seen)
        new_items_by_query[q] = fresh

    cache["seen"] = list(seen)
    save_cache(cache)

    subject, html = build_html_digest(new_items_by_query)
    if subject:
        send_email(subject, html)

    return {"status": "ok", "new_counts": {k: len(v) for k, v in new_items_by_query.items()}}
