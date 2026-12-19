#!/usr/bin/env python3
"""
Slayer Daily Radio Production, QA & Mastering Pipeline (v3)
- Reads editable settings from config.json at the repository root.
- Natural TTS speech cleaning: converts &, $, %, /, and strips brackets, URLs, and robotic symbols.
- Smarter music search: excludes news/podcasts/VOA/talk radio, never falls back to single words
  (fixes "Korean Pop" matching Voice of America), shuffles candidates, and diversifies artists/sources.
- Multi-source Singapore arts & cultural events fallback so the events segment never stalls.
- Retries transient HTTP / Edge TTS failures and validates downloaded MP3 files.
"""
import asyncio
import html
import json
import random
import re
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import edge_tts
import requests

SGT = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config.json"
DATA_DIR = ROOT / "data"
AUDIO_DIR = ROOT / "audio"
HISTORY_FILE = DATA_DIR / "history_register.json"
ARCHIVE_FILE = DATA_DIR / "archive.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; SlayerRadioBot/3.0)"}

SPOKEN_BLOCKLIST_RE = re.compile(
    r"\b(voa|voice of america|bbc|npr|cnn|rfa|radio free|podcast|news|bulletin|"
    r"interview|lecture|sermon|audiobook|speech|talk show|commentary|episode \d+|"
    r"ep\.?\s?\d+|webinar|panel discussion|oral history)\b",
    re.I,
)

GENRE_SYNONYMS = {
    "k-pop": '("k-pop" OR "kpop" OR "korean pop")',
    "kpop": '("k-pop" OR "kpop" OR "korean pop")',
    "korean pop": '("k-pop" OR "kpop" OR "korean pop")',
    "future rave": '("future rave" OR "mainstage edm" OR "progressive rave")',
    "bulgarian folk": '("bulgarian folk" OR "balkan folk" OR "bulgarian music")',
    "russian folk": '("russian folk" OR "balalaika" OR "russian traditional")',
    "black metal": '("black metal" OR "atmospheric black metal")',
    "funky beats": '("funky beats" OR "funk breakbeat" OR "nu funk")',
    "funky sounds": '("funky" OR "funk groove" OR "instrumental funk")',
    "disco": '("disco" OR "nu-disco" OR "boogie disco")',
}

DEFAULT_CONFIG = {
    "station_name": "Slayer",
    "broadcast_time_sgt": "07:00",
    "voice": "en-GB-RyanNeural",
    "speech_rate": "-3%",
    "music_max_seconds": 330,
    "music_order": ["russian-folk", "bulgarian-folk", "future-rave", "neurofunk", "cumbia", "black-metal"],
    "genres": {
        "russian-folk": {"name": "Russian Folk", "archive_query": 'collection:(jamendo OR opensource_audio) AND ("russian folk" OR balalaika) AND mediatype:audio'},
        "bulgarian-folk": {"name": "Bulgarian Folk", "archive_query": 'collection:(jamendo OR opensource_audio) AND ("bulgarian folk" OR "balkan folk") AND mediatype:audio'},
        "future-rave": {"name": "Future Rave", "archive_query": 'collection:(jamendo OR opensource_audio) AND "future rave" AND mediatype:audio'},
        "neurofunk": {"name": "Neurofunk", "archive_query": 'collection:(jamendo OR opensource_audio) AND neurofunk AND mediatype:audio'},
        "cumbia": {"name": "Cumbia", "archive_query": 'collection:(jamendo OR opensource_audio) AND cumbia AND mediatype:audio'},
        "black-metal": {"name": "Black Metal", "archive_query": 'collection:(jamendo OR opensource_audio) AND "black metal" AND mediatype:audio'},
    },
    "news_feeds": [
        {"name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml"},
        {"name": "Al Jazeera", "url": "https://www.aljazeera.com/xml/rss/all.xml"},
        {"name": "WHO News", "url": "https://www.who.int/rss-feeds/news-english.xml"},
    ],
    "singapore_events": {
        "max_events": 5,
        "google_news_rss": "https://news.google.com/rss/search?q=Singapore+(concert+OR+exhibition+OR+theatre+OR+festival)+tickets+this+week&hl=en-SG&gl=SG&ceid=SG:en",
    },
    "psych_quotes": [
        {
            "quote": "Between stimulus and response there is a space. In that space is our power to choose our response. — Viktor Frankl",
            "clinical_phrase": "When a session feels tense or stuck, pause in that space—your steadiness is often the most therapeutic intervention you offer.",
            "motivational_phrase": "You've spent years building the capacity to stay calm where others feel overwhelmed. Trust that hard-earned poise today.",
        }
    ],
    "closing_reflections": [
        {"theme": "Intellectual Curiosity & Perspective", "text": "Carrying a beginner's curiosity into familiar routines allows seasoned expertise and fresh observation to coexist without cynicism."}
    ],
}


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def clean_html(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()


def _replace_currency(m: re.Match) -> str:
    prefix = (m.group(1) or "").upper()
    dollars = m.group(2).replace(",", "")
    cents = m.group(3)
    unit = "Singapore dollars" if prefix in ("SGD", "S$") else "dollars"
    if cents and cents != "00":
        return f"{dollars} {unit} and {cents} cents"
    if dollars == "1":
        unit = "Singapore dollar" if prefix in ("SGD", "S$") else "dollar"
    return f"{dollars} {unit}"


def clean_for_speech(text: str) -> str:
    """Convert symbols/punctuation into natural spoken English for fluid TTS."""
    t = html.unescape(text or "")
    # Remove URLs and markdown/HTML artifacts
    t = re.sub(r"https?://\S+|www\.\S+", "", t)
    t = re.sub(r"<[^>]+>", " ", t)
    # Remove trailing news-source tags like " - The Straits Times" (only hyphen/pipe, keep em-dash attribution)
    t = re.sub(r"\s+[-|]\s+[A-Z][A-Za-z0-9 &.'-]{2,40}$", "", t)
    # Replace currency amounts before stripping symbols
    t = re.sub(r"(?:\b(SGD|S\$)|(\$))\s?(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{2}))?\b", lambda m: _replace_currency(type("M", (), {"group": lambda _, i: {1: m.group(1) or m.group(2), 2: m.group(3), 3: m.group(4)}[i]})()), t)
    # Natural word replacements
    t = t.replace("&", " and ")
    t = t.replace("%", " percent ")
    t = t.replace("+", " plus ")
    t = re.sub(r"\s*/\s*", " or ", t)
    t = t.replace("—", ", ").replace("–", ", ")
    t = t.replace("·", ", ").replace("•", ", ").replace("|", ", ")
    # Remove bracketed noise or unwrap short parentheses cleanly
    t = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", t)
    t = re.sub(r"\(([^)]{1,60})\)", r", \1, ", t)
    t = re.sub(r"[()\[\]{}\"*_~`^#@]", " ", t)
    # Normalize ellipses and stray dots
    t = re.sub(r"\.{2,}", ". ", t)
    t = re.sub(r"\s+\.", ".", t)
    t = re.sub(r",\s*,+", ", ", t)
    t = re.sub(r",\s*\.", ".", t)
    t = re.sub(r"\s*:\s*", ", ", t)
    t = re.sub(r"\s*;\s*", ", ", t)
    # Collapse whitespace and tighten punctuation spacing
    t = re.sub(r"\s+([,.!?])", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip(" ,.")
    if t and t[-1] not in ".!?":
        t += "."
    return t


def fetch_rss_news(feeds: list[dict], used_urls: set) -> list[dict]:
    stories = []
    for feed in feeds:
        source_name = feed.get("name", "News")
        url = feed.get("url", "")
        if not url:
            continue
        try:
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:8]:
                title = clean_html(item.findtext("title") or "")
                link = (item.findtext("link") or "").strip()
                desc = clean_html(item.findtext("description") or "")
                pub = (item.findtext("pubDate") or "").strip()
                if title and link and link not in used_urls:
                    stories.append({
                        "title": title, "url": link, "summary": desc[:320],
                        "pubDate": pub, "source": source_name,
                    })
                if len(stories) >= 6:
                    break
        except Exception as e:
            print(f"RSS warning ({source_name}): {e}")
        if len(stories) >= 6:
            break

    if not stories:
        for feed in feeds:
            source_name = feed.get("name", "News")
            url = feed.get("url", "")
            if not url:
                continue
            try:
                r = requests.get(url, headers=UA, timeout=20)
                if not r.ok:
                    continue
                root = ET.fromstring(r.text)
                for item in root.findall(".//item")[:3]:
                    title = clean_html(item.findtext("title") or "")
                    link = (item.findtext("link") or "").strip()
                    desc = clean_html(item.findtext("description") or "")
                    if title and link:
                        stories.append({
                            "title": title, "url": link, "summary": desc[:320],
                            "pubDate": (item.findtext("pubDate") or "").strip(), "source": source_name,
                        })
                    if len(stories) >= 6:
                        break
            except Exception as e:
                print(f"RSS fallback warning ({source_name}): {e}")
            if len(stories) >= 6:
                break
    return stories[:6]


def _fetch_google_news_sg_events(rss_url: str, max_ev: int, existing_titles: set) -> list[dict]:
    found = []
    try:
        r = requests.get(rss_url, headers=UA, timeout=20)
        if not r.ok:
            return found
        root = ET.fromstring(r.text)
        for item in root.findall(".//item")[:12]:
            raw_title = clean_html(item.findtext("title") or "")
            title = re.sub(r"\s+[-–—]\s+[A-Za-z0-9 &.'-]{2,40}$", "", raw_title).strip()
            link = (item.findtext("link") or "").strip()
            raw_desc = clean_html(item.findtext("description") or "")
            # Google News RSS descriptions often just echo the title + source; avoid repeating title
            desc = raw_desc if (len(raw_desc) > len(title) + 20) else ""
            price_m = re.search(r"((?:SGD|S\$|\$)\s?\d+(?:\.\d{2})?|Free\b)", f"{title} {desc}", re.I)
            price_str = price_m.group(1) if price_m else "check the official listing for ticket pricing"
            if title and link and title.lower() not in existing_titles:
                existing_titles.add(title.lower())
                found.append({
                    "title": title,
                    "summary": desc[:200],
                    "price": price_str,
                    "url": link,
                    "source": "Singapore Arts",
                })
            if len(found) >= max_ev:
                break
    except Exception as e:
        print(f"SG RSS warning: {e}")
    return found


def fetch_singapore_events(sg_cfg: dict) -> list[dict]:
    events = []
    seen_titles = set()
    max_ev = int(sg_cfg.get("max_events", 5))

    # 1. Esplanade JSON-LD
    try:
        r = requests.get("https://www.esplanade.com/whats-on", headers=UA, timeout=20)
        if r.ok:
            for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', r.text, re.S):
                try:
                    data = json.loads(block)
                    items = data if isinstance(data, list) else [data]
                    for obj in items:
                        if obj.get("@type") in ("Event", "MusicEvent", "TheaterEvent", "ExhibitionEvent"):
                            name = clean_html(obj.get("name", ""))
                            desc = clean_html(obj.get("description", ""))[:220]
                            url = obj.get("url") or "https://www.esplanade.com/whats-on"
                            offers = obj.get("offers") or {}
                            if isinstance(offers, list):
                                offers = offers[0] if offers else {}
                            price = offers.get("price")
                            curr = offers.get("priceCurrency", "SGD")
                            price_str = f"{curr} {price}" if price else "check Esplanade for free and ticketed entry"
                            if name and name.lower() not in seen_titles:
                                seen_titles.add(name.lower())
                                events.append({
                                    "title": name,
                                    "summary": desc or "Live arts programme at Esplanade.",
                                    "price": price_str,
                                    "url": url,
                                    "source": "Esplanade",
                                })
                except Exception:
                    continue
    except Exception as e:
        print(f"Esplanade browse warning: {e}")

    # 2. National Gallery Singapore exhibitions
    if len(events) < max_ev:
        try:
            r = requests.get("https://www.nationalgallery.sg/sg/en/whats-on.html", headers=UA, timeout=20)
            if r.ok:
                for m in re.finditer(r'href="(/sg/en/exhibitions/[^"]+\.html)"[^>]*>(.*?)</a>', r.text, re.S):
                    title = clean_html(m.group(2))
                    if len(title) > 6 and title.lower() not in seen_titles:
                        seen_titles.add(title.lower())
                        events.append({
                            "title": title,
                            "summary": "Exhibition on view at National Gallery Singapore.",
                            "price": "free for citizens and permanent residents",
                            "url": "https://www.nationalgallery.sg" + m.group(1),
                            "source": "National Gallery SG",
                        })
                    if len(events) >= max_ev:
                        break
        except Exception as e:
            print(f"NGS browse warning: {e}")

    # 3. Configured Google News RSS for Singapore events
    if len(events) < max_ev and sg_cfg.get("google_news_rss"):
        events.extend(_fetch_google_news_sg_events(sg_cfg["google_news_rss"], max_ev - len(events), seen_titles))

    # 4. Broad fallback RSS so the Singapore events segment is never empty
    if len(events) < max_ev:
        broad_rss = (
            "https://news.google.com/rss/search?"
            "q=Singapore+(concert+OR+exhibition+OR+theatre+OR+musical+OR+museum+OR+festival)"
            "&hl=en-SG&gl=SG&ceid=SG:en"
        )
        events.extend(_fetch_google_news_sg_events(broad_rss, max_ev - len(events), seen_titles))

    return events[:max_ev]


def _normalize_creator(creator) -> str:
    if isinstance(creator, list):
        creator = creator[0] if creator else ""
    return re.sub(r"\s+", " ", str(creator or "Archive Artist")).strip().lower()


def _is_spoken_or_news(doc: dict) -> bool:
    title = str(doc.get("title") or "")
    creator = _normalize_creator(doc.get("creator"))
    subj = doc.get("subject") or ""
    if isinstance(subj, list):
        subj = " ".join(str(x) for x in subj)
    colls = doc.get("collection") or ""
    if isinstance(colls, list):
        colls = " ".join(str(x) for x in colls)
    blob = f"{title} {creator} {subj} {colls}"
    return bool(SPOKEN_BLOCKLIST_RE.search(blob))


def search_archive_docs(query: str, max_pages: int = 4, rows: int = 50) -> list[dict]:
    url = "https://archive.org/advancedsearch.php"
    exclude_clause = (
        ' AND NOT subject:(news OR podcast OR speech OR radio OR "voice of america" '
        'OR interview OR lecture OR audiobook OR sermon)'
    )
    full_q = query if "AND NOT subject:" in query else f"({query}){exclude_clause}"

    all_docs = []
    for page in range(1, max_pages + 1):
        params = {
            "q": full_q,
            "fl[]": ["identifier", "title", "creator", "licenseurl", "subject", "collection"],
            "rows": rows,
            "page": page,
            "output": "json",
        }
        try:
            r = requests.get(url, params=params, headers=UA, timeout=25)
            r.raise_for_status()
            docs = r.json().get("response", {}).get("docs", [])
            if not docs:
                break
            all_docs.extend(docs)
            if len(docs) < rows:
                break
        except Exception as e:
            print(f"Archive search warning (page {page}): {e}")
            break
    return all_docs


def download_valid_mp3(dl_url: str, dest: Path) -> bool:
    try:
        r = requests.get(dl_url, headers=UA, timeout=60, stream=True)
        if not r.ok:
            return False
        content_type = (r.headers.get("Content-Type") or "").lower()
        if "text/html" in content_type:
            return False
        data = r.content
        if len(data) < 100_000:
            return False
        dest.write_bytes(data)
        return True
    except Exception as e:
        print(f"Download warning ({dl_url}): {e}")
        return False


def build_genre_queries(genre_name: str, configured_query: str) -> list[str]:
    key = genre_name.strip().lower()
    syn = GENRE_SYNONYMS.get(key)
    queries = []
    if configured_query:
        queries.append(configured_query)
    if syn:
        queries.append(f"collection:(jamendo OR opensource_audio OR netlabels) AND {syn} AND mediatype:audio")
        queries.append(f"{syn} AND (subject:music OR collection:jamendo OR collection:netlabels) AND mediatype:audio")
    else:
        queries.append(f'collection:(jamendo OR opensource_audio OR netlabels) AND "{key}" AND mediatype:audio')
        queries.append(f'"{key}" AND (subject:music OR collection:jamendo OR collection:netlabels) AND mediatype:audio')
    # NOTE: Intentionally NO single-word fallback (prevents "Korean Pop" -> "korean" -> VOA news!)
    return list(dict.fromkeys(queries))


def fetch_and_download_track(
    genre_slug: str,
    genre_name: str,
    query: str,
    used_ids: set,
    recent_creators: set,
    picked_creators_today: set,
    dest: Path,
) -> dict:
    queries_to_try = build_genre_queries(genre_name, query)

    for allow_reuse in (False, True):
        if allow_reuse:
            print(f"  [fallback] Recycling older pool for {genre_name} (all unused exhausted).")
        for q in queries_to_try:
            docs = search_archive_docs(q, max_pages=4, rows=50)
            # Filter out spoken-word / news / VOA / podcasts
            music_docs = [d for d in docs if d.get("identifier") and not _is_spoken_or_news(d)]
            random.shuffle(music_docs)

            # Prioritize unseen creators / uploaders for maximum variety
            fresh_creator_docs = []
            other_docs = []
            for d in music_docs:
                c = _normalize_creator(d.get("creator"))
                if not allow_reuse and d["identifier"] in used_ids:
                    continue
                if c in picked_creators_today:
                    continue
                if c not in recent_creators:
                    fresh_creator_docs.append(d)
                else:
                    other_docs.append(d)

            for doc in fresh_creator_docs + other_docs:
                ident = doc["identifier"]
                creator_raw = doc.get("creator")
                if isinstance(creator_raw, list):
                    creator_raw = creator_raw[0] if creator_raw else "Archive Artist"
                creator_str = str(creator_raw or "Archive Artist").strip()
                creator_norm = _normalize_creator(creator_str)

                try:
                    meta_r = requests.get(f"https://archive.org/metadata/{ident}", headers=UA, timeout=25)
                    if not meta_r.ok:
                        continue
                    files = meta_r.json().get("files", [])
                except Exception:
                    continue

                mp3_candidates = [
                    f for f in files
                    if f.get("name", "").lower().endswith(".mp3")
                    and "sample" not in f.get("name", "").lower()
                    and 1_500_000 <= int(f.get("size", 0) or 0) <= 12_000_000
                ] or [
                    f for f in files
                    if f.get("name", "").lower().endswith(".mp3")
                    and "sample" not in f.get("name", "").lower()
                    and int(f.get("size", 0) or 0) >= 800_000
                ]
                if not mp3_candidates:
                    continue

                random.shuffle(mp3_candidates)
                chosen = mp3_candidates[0]
                dl_url = f"https://archive.org/download/{ident}/{urllib.parse.quote(chosen['name'])}"
                if not download_valid_mp3(dl_url, dest):
                    continue

                try:
                    raw_dur = get_duration(dest)
                    if raw_dur < 45 or raw_dur > 900:
                        dest.unlink(missing_ok=True)
                        continue
                except Exception:
                    dest.unlink(missing_ok=True)
                    continue

                picked_creators_today.add(creator_norm)
                return {
                    "genre_slug": genre_slug,
                    "genre": genre_name,
                    "recording_id": ident,
                    "title": str(doc.get("title") or ident),
                    "artist": creator_str,
                    "creator_norm": creator_norm,
                    "license": doc.get("licenseurl") or "Creative Commons / Public Archive",
                    "source_url": f"https://archive.org/details/{ident}",
                    "download_url": dl_url,
                }

    raise RuntimeError(f"Could not find any valid music MP3 for genre {genre_name}")


async def synth_tts(text: str, out_mp3: Path, voice: str, rate: str, retries: int = 3):
    safe_text = clean_for_speech(text) or "Slayer Radio daily broadcast."
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            comm = edge_tts.Communicate(safe_text, voice, rate=rate)
            await comm.save(str(out_mp3))
            if out_mp3.exists() and out_mp3.stat().st_size > 1000:
                return
        except Exception as e:
            last_err = e
            print(f"TTS attempt {attempt}/{retries} failed ({out_mp3.name}): {e}")
            await asyncio.sleep(2 * attempt)
    raise RuntimeError(f"TTS failed for {out_mp3.name}: {last_err}")


def run_ffmpeg(args: list[str]):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


def get_duration(path: Path) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True,
    ).strip()
    return float(out)


def main():
    cfg = load_json(CONFIG_FILE, DEFAULT_CONFIG)
    station = cfg.get("station_name", "Slayer")
    voice = cfg.get("voice", "en-GB-RyanNeural")
    rate = cfg.get("speech_rate", "-3%")
    max_music_sec = str(int(cfg.get("music_max_seconds", 330)))

    now_sgt = datetime.now(SGT)
    date_str = now_sgt.strftime("%Y-%m-%d")
    label_str = now_sgt.strftime("%a, %d %b %Y")
    spoken_date = now_sgt.strftime("%A, %d %B %Y")
    print(f"=== Slayer Radio build starting for {date_str} ({label_str}) ===")

    history = load_json(
        HISTORY_FILE,
        {"news_urls": [], "recording_ids": [], "recent_creators": [], "psych_idx": 0, "reflection_idx": 0},
    )
    used_news = set(history.get("news_urls", []))
    used_recs = set(history.get("recording_ids", []))
    recent_creators = set(history.get("recent_creators", [])[-60:])

    print("[1/5] Fetching RSS news...")
    news_items = fetch_rss_news(cfg.get("news_feeds", DEFAULT_CONFIG["news_feeds"]), used_news)
    print(f"      Got {len(news_items)} news items.")

    print("[2/5] Fetching Singapore arts & cultural events...")
    sg_events = fetch_singapore_events(cfg.get("singapore_events", DEFAULT_CONFIG["singapore_events"]))
    print(f"      Got {len(sg_events)} Singapore events.")

    work = Path("/tmp/slayer_build") / date_str
    work.mkdir(parents=True, exist_ok=True)

    print("[3/5] Selecting & downloading music tracks (diversified sources)...")
    genres_map = cfg.get("genres", DEFAULT_CONFIG["genres"])
    order = cfg.get("music_order", DEFAULT_CONFIG["music_order"])
    tracks = []
    music_files = {}
    picked_creators_today = set()

    for slug in order:
        if slug not in genres_map:
            continue
        g_name = genres_map[slug]["name"]
        g_query = genres_map[slug]["archive_query"]
        dest = work / f"music_{slug}.mp3"
        print(f"      -> {g_name} ...")
        try:
            tr = fetch_and_download_track(
                slug, g_name, g_query, used_recs, recent_creators, picked_creators_today, dest
            )
            tracks.append(tr)
            music_files[slug] = dest
            print(f"         OK: {tr['title']} by {tr['artist']} ({tr['recording_id']})")
        except Exception as e:
            print(f"         SKIP ({g_name}): {e}")

    if not tracks:
        sys.exit("FATAL: No valid music tracks could be downloaded for any configured genre.")

    quotes = cfg.get("psych_quotes", DEFAULT_CONFIG["psych_quotes"])
    refls = cfg.get("closing_reflections", DEFAULT_CONFIG["closing_reflections"])
    p_idx = history.get("psych_idx", 0) % len(quotes)
    r_idx = history.get("reflection_idx", 0) % len(refls)
    psych = quotes[p_idx]
    refl = refls[r_idx]

    news_script = (
        " ".join(
            f"From {n['source']}. {clean_for_speech(n['title'])} {clean_for_speech(n['summary'])}"
            for n in news_items
        )
        or "No major international bulletin updates could be retrieved today."
    )
    intro_text = (
        f"Good morning. This is {station}, your daily Singapore broadcast for {spoken_date}. "
        f"Coming up today: international headlines, {len(tracks)} curated music genres, "
        f"a guide to arts and cultural events in Singapore, quote-based psychological reinforcement, "
        f"and a closing reflection."
    )

    if sg_events:
        arts_spoken_items = []
        for ev in sg_events:
            line = f"{clean_for_speech(ev['title'])}"
            if ev.get("summary"):
                line += f" {clean_for_speech(ev['summary'])}"
            if ev.get("price"):
                line += f" Ticket details, {clean_for_speech(ev['price'])}"
            arts_spoken_items.append(line)
        arts_text = "Here is what is happening in Singapore arts and culture. " + " ".join(arts_spoken_items)
        arts_body = " · ".join(f"{ev['title']} ({ev['price']})" for ev in sg_events)
        arts_meta = [
            {"label": ev["source"], "value": f"{ev['title'][:38]} ({ev['price']})", "url": ev["url"]}
            for ev in sg_events
        ]
    else:
        arts_text = (
            "For current concerts, theatre, and exhibitions in Singapore, check the latest listings "
            "at Esplanade, National Gallery Singapore, and SISTIC."
        )
        arts_body = arts_text
        arts_meta = [{"label": "Esplanade", "value": "What's On", "url": "https://www.esplanade.com/whats-on"}]

    psych_text = (
        f"Personal psychological reinforcement. "
        f"{clean_for_speech(psych['quote'])} "
        f"{clean_for_speech(psych['clinical_phrase'])} "
        f"{clean_for_speech(psych['motivational_phrase'])}"
    )
    closing_text = (
        f"Closing reflection on {clean_for_speech(refl['theme'])} "
        f"{clean_for_speech(refl['text'])} "
        f"Thank you for listening to {station}. Have a grounded day ahead."
    )

    tts_specs = [
        ("intro", f"{station} Opening", "01 · OPENING", f"Good Morning — This is {station}", intro_text, [{"label": "Broadcast", "value": f"{cfg.get('broadcast_time_sgt', '07:00')} SGT"}], "station"),
        ("news", "International News Bulletin", "02 · INTERNATIONAL NEWS", f"{len(news_items)} Verified Stories", news_script, [{"label": n["source"], "value": n["title"][:45], "url": n["url"]} for n in news_items], "news"),
        ("arts", "Singapore Arts & Cultural Guide", "07 · SINGAPORE ARTS", f"{len(sg_events)} Events This Week", arts_body, arts_meta, "events"),
        ("psych", "Personal Psychological Reinforcement", "10 · CLINICAL & MOTIVATIONAL REINFORCEMENT", psych["quote"], f"{psych['clinical_phrase']} {psych['motivational_phrase']}", [{"label": "Clinical", "value": psych["clinical_phrase"][:65] + "..."}, {"label": "Motivational", "value": psych["motivational_phrase"][:65] + "..."}], "psych"),
        ("closing", "Daily Closing Reflection", "11 · CLOSING REFLECTION", refl["theme"], closing_text, [{"label": "Theme", "value": refl["theme"]}], "closing"),
    ]

    print("[4/5] Synthesising fluid TTS voiceovers...")
    tts_files = {}
    for seg_id, _, _, _, text, _, _ in tts_specs:
        mp3_p = work / f"tts_{seg_id}.mp3"
        asyncio.run(synth_tts(text, mp3_p, voice, rate))
        tts_files[seg_id] = mp3_p

    music_entries = [
        (
            f"m{i+1}",
            f"{t['genre']}: {t['title']}",
            f"MUSIC — {t['genre'].upper()}",
            t["title"],
            f"Performed by {t['artist']}",
            [{"label": "Artist", "value": t["artist"]}, {"label": "Archive", "value": t["recording_id"], "url": t["source_url"]}],
            "music",
            music_files[t["genre_slug"]],
        )
        for i, t in enumerate(tracks)
    ]

    split = min(4, len(music_entries))
    ordered = [tts_specs[0], tts_specs[1], *music_entries[:split], tts_specs[2], *music_entries[split:], tts_specs[3], tts_specs[4]]

    print("[5/5] Mastering 192 kbps MP3 & updating manifests...")
    norm_wavs = []
    manifest_segs = []
    cursor = 0.0
    for idx, item in enumerate(ordered):
        if len(item) == 7:
            seg_id, title, kicker, heading, body, meta, seg_type = item
            src = tts_files[seg_id]
            ff_args = ["-i", str(src), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.35"]
        else:
            seg_id, title, kicker, heading, body, meta, seg_type, src = item
            ff_args = ["-i", str(src), "-t", max_music_sec, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.5"]

        wav_out = work / f"{idx:02d}_{seg_id}.wav"
        run_ffmpeg([*ff_args, "-ar", "44100", "-ac", "2", str(wav_out)])
        dur = get_duration(wav_out)
        if dur < 1.0:
            print(f"      Warning: skipped short segment {seg_id} ({dur:.2f}s)")
            continue
        norm_wavs.append(wav_out)
        manifest_segs.append({
            "id": seg_id, "type": seg_type, "start": round(cursor, 2), "end": round(cursor + dur, 2),
            "title": title, "kicker": kicker, "heading": heading, "body": body[:340], "meta": meta,
        })
        cursor += dur

    concat_file = work / "concat.txt"
    concat_file.write_text("\n".join(f"file '{w.resolve()}'" for w in norm_wavs), encoding="utf-8")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    out_mp3 = AUDIO_DIR / f"{date_str}.mp3"
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(concat_file), "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "44100", str(out_mp3)])

    size_mb = out_mp3.stat().st_size / (1024 * 1024)
    if not out_mp3.exists() or size_mb < 0.1 or size_mb > 95:
        sys.exit(f"QA FAIL: Output MP3 size {size_mb:.1f} MB out of range")

    total_dur = round(get_duration(out_mp3), 2)
    ep_obj = {"date": date_str, "label": label_str, "audioUrl": f"./audio/{date_str}.mp3", "durationSec": total_dur, "segments": manifest_segs}
    save_json(DATA_DIR / date_str / "manifest.json", ep_obj)

    archive = load_json(ARCHIVE_FILE, {"episodes": []})
    episodes = [e for e in archive.get("episodes", []) if e.get("date") != date_str]
    episodes.insert(0, ep_obj)
    save_json(ARCHIVE_FILE, {"episodes": episodes[:60]})

    history["news_urls"] = list(used_news | {n["url"] for n in news_items})[-500:]
    history["recording_ids"] = list(used_recs | {t["recording_id"] for t in tracks})[-1000:]
    new_creators = list(history.get("recent_creators", [])) + [t["creator_norm"] for t in tracks]
    history["recent_creators"] = new_creators[-120:]
    history["psych_idx"] = p_idx + 1
    history["reflection_idx"] = r_idx + 1
    save_json(HISTORY_FILE, history)
    print(f"QA PASS & Published {out_mp3} ({total_dur}s / {total_dur/60:.1f} min, {size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
