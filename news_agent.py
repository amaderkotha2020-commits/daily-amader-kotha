import os, re, json, time, hashlib, logging
from difflib import SequenceMatcher
from datetime import datetime, timezone
from urllib.parse import urlparse
import feedparser, requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
FEEDS = {
    "প্রথম আলো": "https://www.prothomalo.com/feed/",
    "bdnews24": "https://bdnews24.com/?output=rss",
    "যুগান্তর": "https://www.jugantor.com/feed",
    "কালের কণ্ঠ": "https://www.kalerkantho.com/rss.xml",
    "জাগো নিউজ": "https://www.jagonews24.com/rss/rss.xml",
    "The Daily Star": "https://www.thedailystar.net/frontpage/rss.xml",
}
SITE = os.environ.get("WPCOM_SITE", "dailyamaderkotha.wordpress.com")
TOKEN = os.environ.get("WPCOM_TOKEN")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
STATE_FILE = "processed.json"
HEADERS = {"User-Agent": "DailyAmaderKothaNewsAgent/1.0"}

def clean(s):
    return re.sub(r"[^\w\u0980-\u09ff]+", " ", (s or "").lower()).strip()

def similar(a, b):
    aa, bb = clean(a), clean(b)
    if not aa or not bb: return False
    ratio = SequenceMatcher(None, aa, bb).ratio()
    wa, wb = set(aa.split()), set(bb.split())
    overlap = len(wa & wb) / max(1, min(len(wa), len(wb)))
    return ratio >= 0.48 or overlap >= 0.55

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f: return json.load(f)
    except Exception: return {"seen": []}

def save_state(state):
    state["seen"] = state.get("seen", [])[-1000:]
    with open(STATE_FILE, "w", encoding="utf-8") as f: json.dump(state, f, ensure_ascii=False, indent=2)

def fetch_items():
    items=[]
    for source, url in FEEDS.items():
        try:
            parsed=feedparser.parse(url)
            if parsed.bozo and not parsed.entries: logging.warning("Feed failed: %s", source); continue
            for e in parsed.entries[:25]:
                title=(e.get("title") or "").strip()
                link=e.get("link") or ""
                if not title or not link: continue
                image=""
                for m in e.get("media_content", []) + e.get("media_thumbnail", []):
                    if m.get("url"): image=m["url"]; break
                if not image:
                    for enc in e.get("enclosures", []):
                        if enc.get("type","").startswith("image/"): image=enc.get("href",""); break
                items.append({"source":source,"title":title,"link":link,"summary":re.sub("<[^>]+>"," ",e.get("summary",""))[:2500],"image":image,"published":e.get("published","")})
        except Exception as ex: logging.warning("Feed error %s: %s",source,ex)
    return items

def make_groups(items):
    groups=[]
    for item in items:
        for group in groups:
            if similar(item["title"], group[0]["title"]):
                if item["source"] not in [x["source"] for x in group]: group.append(item)
                break
        else: groups.append([item])
    return [g for g in groups if len(g)>=2]

def gemini_article(group):
    evidence="\n\n".join(f'Source: {x["source"]}\nTitle: {x["title"]}\nSummary: {x["summary"]}\nURL: {x["link"]}' for x in group)
    prompt=f"""আপনি দৈনিক আমাদের কথার সংবাদ ডেস্ক। নিচের অন্তত দুইটি সূত্রে প্রকাশিত একই ঘটনার তথ্যের ভিত্তিতে নিরপেক্ষ, সংযত বাংলা সংবাদ তৈরি করুন। কোনো অনুপস্থিত তথ্য, উদ্ধৃতি, সংখ্যা বা দাবি বানাবেন না। মতামত/অনুমান বাদ দিন। কেরানীগঞ্জ/ঢাকার খবর অগ্রাধিকার পাবে। ২-৪টি ছোট অনুচ্ছেদ লিখুন। JSON ছাড়া কিছু দেবেন না: {{"title":"শিরোনাম","content":"অনুচ্ছেদসহ সংবাদ","excerpt":"সংক্ষিপ্ত সারাংশ","category":"বাংলাদেশ/রাজনীতি/কেরানীগঞ্জ/ঢাকা/আন্তর্জাতিক/অন্যান্য"}}\n\nতথ্য:\n{evidence}"""
    url=f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key={GEMINI_KEY}"
    r=requests.post(url,json={"contents":[{"parts":[{"text":prompt}]}],"generationConfig":{"responseMimeType":"application/json"}},timeout=60)
    r.raise_for_status()
    raw=r.json()["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(raw)

def upload_image(image_url):
    if not image_url: return None
    try:
        r=requests.get(image_url,headers=HEADERS,timeout=25); r.raise_for_status()
        if len(r.content)>8*1024*1024 or not r.headers.get("content-type","").startswith("image/"): return None
        name=os.path.basename(urlparse(image_url).path) or "news-image.jpg"
        api=f"https://public-api.wordpress.com/rest/v1.1/sites/{SITE}/media/new"
        up=requests.post(api,headers={"Authorization":f"Bearer {TOKEN}"},files={"media":(name,r.content,r.headers.get("content-type","image/jpeg"))},timeout=60)
        up.raise_for_status()
        data=up.json()
        return data.get("media", [{}])[0].get("ID") or data.get("ID")
    except Exception as ex:
        logging.warning("Image upload skipped: %s",ex); return None

def create_draft(article, group):
    api=f"https://public-api.wordpress.com/rest/v1.1/sites/{SITE}/posts/new"
    media_id=upload_image(next((x["image"] for x in group if x.get("image")), ""))
    sources="\n\nসূত্র: "+" | ".join(f'{x["source"]}: {x["link"]}' for x in group)
    body=article["content"] + sources
    payload={"title":article["title"],"content":body,"excerpt":article.get("excerpt",""),"status":"draft","format":"standard"}
    if media_id: payload["featured_image"]=media_id
    r=requests.post(api,headers={"Authorization":f"Bearer {TOKEN}"},data=payload,timeout=60)
    r.raise_for_status()
    return r.json()

def main():
    if not TOKEN or not GEMINI_KEY:
        raise SystemExit("Missing GitHub secrets: WPCOM_TOKEN and GEMINI_API_KEY. No posts were created.")
    state=load_state(); seen=set(state.get("seen",[]))
    items=fetch_items()
    logging.info("Collected %d RSS items",len(items))
    groups=make_groups(items)
    created=0
    for group in groups:
        key=hashlib.sha256("|".join(sorted(x["link"] for x in group)).encode()).hexdigest()
        if key in seen: continue
        try:
            article=gemini_article(group)
            if not article.get("title") or not article.get("content"): continue
            post=create_draft(article,group)
            seen.add(key); created+=1
            logging.info("Created draft: %s (ID %s)",article["title"],post.get("ID"))
            if created>=3: break
            time.sleep(2)
        except Exception as ex: logging.exception("Group skipped: %s",ex)
    state["seen"]=list(seen); save_state(state)
    logging.info("Finished. Drafts created: %d",created)

if __name__=="__main__": main()
