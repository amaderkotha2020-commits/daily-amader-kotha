import os, re, sys, html, hashlib
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher
from urllib.parse import urlparse
import requests, feedparser

SITE = "dailyamaderkotha.wordpress.com"
FEEDS = {
    "Prothom Alo": "https://www.prothomalo.com/feed/",
    "bdnews24": "https://bdnews24.com/?output=rss",
    "Jugantor": "https://www.jugantor.com/feed",
    "Kaler Kantho": "https://www.kalerkantho.com/rss.xml",
    "Jago News": "https://www.jagonews24.com/rss/rss.xml",
    "The Daily Star": "https://www.thedailystar.net/frontpage/rss.xml",
}
HEADERS = {"User-Agent": "DailyAmaderKothaNewsAgent/1.0"}
TOKEN = os.environ.get("WPCOM_TOKEN", "").strip()
GEMINI = os.environ.get("GEMINI_API_KEY", "").strip()

def clean(s):
    return re.sub(r"\\s+", " ", html.unescape(re.sub("<[^>]+>", " ", s or ""))).strip()

def tokens(s):
    return set(re.findall(r"[a-z0-9\\u0980-\\u09ff]{3,}", (s or "").lower()))

def similarity(a, b):
    ta, tb = tokens(a), tokens(b)
    jac = len(ta & tb) / max(1, len(ta | tb))
    return max(jac, SequenceMatcher(None, a.lower(), b.lower()).ratio() * .75)

def fetch_articles():
    found = []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=8)
    for source, url in FEEDS.items():
        try:
            feed = feedparser.parse(url, request_headers=HEADERS)
            for e in feed.entries[:30]:
                title = clean(e.get("title"))
                link = e.get("link", "")
                summary = clean(e.get("summary") or e.get("description") or "")
                if not title or not link:
                    continue
                published = e.get("published_parsed") or e.get("updated_parsed")
                if published:
                    import time
                    dt = datetime.fromtimestamp(time.mktime(published), timezone.utc)
                    if dt < cutoff:
                        continue
                image = ""
                media = e.get("media_content") or []
                if media:
                    image = media[0].get("url", "")
                if not image:
                    for enc in e.get("enclosures", []):
                        if enc.get("type", "").startswith("image/"):
                            image = enc.get("href", "")
                            break
                found.append({"source": source, "title": title, "link": link, "summary": summary[:2500], "image": image})
        except Exception as ex:
            print(f"Feed error {source}: {ex}")
    return found

def clusters(items):
    groups = []
    for item in items:
        match = None
        for group in groups:
            if similarity(item["title"], group[0]["title"]) >= .22:
                match = group
                break
        if match is None:
            groups.append([item])
        else:
            match.append(item)
    return [g for g in groups if len({x["source"] for x in g}) >= 2]

def gemini_draft(group):
    evidence = "\\n\\n".join(f'Source: {x["source"]}\\nTitle: {x["title"]}\\nSummary: {x["summary"]}\\nURL: {x["link"]}' for x in group)
    prompt = """তুমি দৈনিক আমাদের কথা-এর সংবাদ ডেস্ক। নিচের অন্তত দুইটি সংবাদসূত্রের তথ্যের ভিত্তিতে নিরপেক্ষ, সতর্ক বাংলা সংবাদ খসড়া লেখো। কেবল প্রদত্ত তথ্য ব্যবহার করবে; অনুপস্থিত তথ্য, উদ্ধৃতি, সংখ্যা বা বক্তব্য বানাবে না। মতামত নয়। ২-৪টি ছোট অনুচ্ছেদ লিখবে। JSON ছাড়া কিছু দেবে না। schema: {"title":"সংক্ষিপ্ত শিরোনাম","content":"HTML paragraphs","category":"বাংলাদেশ/কেরানীগঞ্জ/ঢাকা/আন্তর্জাতিক/খেলাধুলা","excerpt":"সংক্ষিপ্ত সারাংশ"}\\n\\nতথ্য:\\n""" + evidence
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent"
    r = requests.post(url, params={"key": GEMINI}, json={"contents":[{"parts":[{"text":prompt}]}],"generationConfig":{"temperature":0.2,"responseMimeType":"application/json"}}, timeout=60)
    r.raise_for_status()
    import json
    raw = r.json()["candidates"][0]["content"]["parts"][0]["text"]
    data = json.loads(raw)
    for key in ("title","content","category","excerpt"):
        if not data.get(key):
            raise ValueError("Gemini response missing " + key)
    return data

def wp_get(path, params=None):
    r = requests.get(f"https://public-api.wordpress.com/rest/v1.1{path}", headers={"Authorization":f"Bearer {TOKEN}"}, params=params, timeout=30)
    r.raise_for_status()
    return r.json()

def upload_image(url):
    if not url:
        return None
    try:
        r = requests.get(url, headers=HEADERS, timeout=25)
        r.raise_for_status()
        if not r.headers.get("content-type","").startswith("image/") or len(r.content) > 8_000_000:
            return None
        name = os.path.basename(urlparse(url).path) or "news-image.jpg"
        up = requests.post(f"https://public-api.wordpress.com/rest/v1.1/sites/{SITE}/media/new",
            headers={"Authorization":f"Bearer {TOKEN}"},
            files={"media":(name,r.content,r.headers.get("content-type","image/jpeg"))}, timeout=60)
        up.raise_for_status()
        media = up.json().get("media", [])
        return media[0].get("ID") if media else None
    except Exception as ex:
        print("Image upload skipped:", ex)
        return None

def create_draft(draft, group):
    params = {"title":draft["title"], "content":draft["content"], "status":"draft",
              "excerpt":draft["excerpt"], "categories":draft["category"],
              "tags":"দৈনিক আমাদের কথা, সংবাদ"}
    image = next((x["image"] for x in group if x.get("image")), "")
    media_id = upload_image(image)
    if media_id:
        params["featured_image"] = media_id
    params["content"] += "<p><strong>সূত্র:</strong> " + " | ".join(f'<a href="{x["link"]}">{x["source"]}</a>' for x in group) + "</p>"
    r = requests.post(f"https://public-api.wordpress.com/rest/v1.1/sites/{SITE}/posts/new",
        headers={"Authorization":f"Bearer {TOKEN}"}, data=params, timeout=60)
    r.raise_for_status()
    post = r.json()
    print("Created draft:", post.get("ID"), post.get("URL"), "featured image:", bool(media_id))

def main():
    if not TOKEN or not GEMINI:
        print("Missing WPCOM_TOKEN or GEMINI_API_KEY GitHub secret.")
        sys.exit(2)
    items = fetch_articles()
    print("Fetched items:", len(items))
    groups = clusters(items)
    print("Cross-source matched groups:", len(groups))
    recent = wp_get(f"/sites/{SITE}/posts", {"number":":20","status":"draft,publish"})
    existing = [clean(p.get("title")) for p in recent.get("posts",[])]
    made = 0
    for group in sorted(groups, key=lambda g: max(x.get("published","") for x in g), reverse=True):
        if made >= 3:
            break
        title = group[0]["title"]
        if any(similarity(title, old) > .65 for old in existing):
            print("Duplicate skipped:", title)
            continue
        try:
            draft = gemini_draft(group)
            create_draft(draft, group)
            made += 1
            existing.append(draft["title"])
        except Exception as ex:
            print("Group failed:", title, ex)
    print("Drafts created:", made)

if __name__ == "__main__":
    main()
