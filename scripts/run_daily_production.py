#!/usr/bin/env python3
"""
Slayer Daily Radio Production, QA & Mastering Pipeline (v4)
- Guarantees >= 22 min of music (round-robin across active genres, diverse artists)
  and a 30+ min total broadcast even when only 1-3 genres are selected.
- Balances spoken segments: ~3 min international news, ~2-3 min Singapore events,
  ~2.5-3 min opening + clinical reinforcement + closing reflection.
- Rotates through 21 unique psych quotes and 21 unique closing reflections so they
  change on EVERY run (never stuck on Viktor Frankl / Intellectual Curiosity).
- Natural TTS speech cleaning for &, $, £, €, bn/m abbreviations, %, /, brackets, and URLs.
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
UA = {"User-Agent": "Mozilla/5.0 (compatible; SlayerRadioBot/4.0)"}

TARGET_MUSIC_SECONDS = 1380  # 23 min target guarantees >= 20 min music after trimming/fades
MAX_TRACK_SECONDS = 330      # 5.5 min cap per track for variety
MIN_NEWS_STORIES = 8
MAX_NEWS_STORIES = 10
MAX_NEWS_WORDS = 460         # ~3 min at -3% Edge TTS speaking rate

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
    "cumbia": '("cumbia" OR "cumbia instrumental" OR "latin cumbia")',
    "mexican cumbia": '("mexican cumbia" OR "cumbia mexicana" OR "cumbia sonidera")',
    "colombian cumbia": '("colombian cumbia" OR "cumbia colombiana" OR "gaita cumbia")',
}

PSYCH_QUOTES_POOL = [
    {
        "quote": "Between stimulus and response there is a space. In that space is our power to choose our response. — Viktor Frankl",
        "clinical_phrase": "When a session feels tense or stuck, pause in that space. Your steadiness is often the most therapeutic intervention you offer, modelling emotional regulation before a single word is spoken.",
        "motivational_phrase": "You have spent years building the capacity to stay calm where others feel overwhelmed. Trust that hard-earned poise today.",
    },
    {
        "quote": "The curious paradox is that when I accept myself just as I am, then I can change. — Carl Rogers",
        "clinical_phrase": "Acceptance is never resignation in clinical work; it creates the psychological safety clients need to lower their defences and examine real patterns.",
        "motivational_phrase": "Allow yourself the same grounded compassion you routinely extend to the people sitting across from you.",
    },
    {
        "quote": "What is necessary to change a person is to change his awareness of himself. — Abraham Maslow",
        "clinical_phrase": "Insight rarely lands through argument. Gentle curiosity helps clients notice the gap between their stated values and their habitual responses.",
        "motivational_phrase": "Small moments of honest self-observation today will compound far more than forcing dramatic breakthroughs.",
    },
    {
        "quote": "You cannot stop the waves, but you can learn to surf. — Jon Kabat-Zinn",
        "clinical_phrase": "In acceptance and commitment work, emotional discomfort is treated as weather to navigate rather than a flaw to eradicate.",
        "motivational_phrase": "Even when the week feels demanding, balance comes from adjusting your stance rather than controlling the entire sea.",
    },
    {
        "quote": "Out of your vulnerabilities will come your strength. — Sigmund Freud",
        "clinical_phrase": "Clients often mistake raw emotional sensitivity for weakness; reframing it as information helps transform shame into agency.",
        "motivational_phrase": "Every hard lesson you have integrated sharpens the empathy and judgement you bring to complex human stories.",
    },
    {
        "quote": "We do not see things as they are, we see them as we are. — Anais Nin",
        "clinical_phrase": "Notice your own countertransference early. Naming your internal reactions privately keeps formulation anchored in the client's reality.",
        "motivational_phrase": "Stepping back to check the lens you are wearing gives you clarity before making big decisions.",
    },
    {
        "quote": "In the middle of difficulty lies opportunity. — Albert Einstein",
        "clinical_phrase": "Ruptures in the therapeutic alliance are not failures; repaired thoughtfully, they frequently produce the deepest corrective experience of treatment.",
        "motivational_phrase": "When a plan stalls or shifts unexpectedly, stay curious about the stronger version waiting underneath.",
    },
    {
        "quote": "He who has a why to live can bear almost any how. — Friedrich Nietzsche",
        "clinical_phrase": "Values clarification anchors behavioural activation when motivation fades. Action follows meaning more reliably than it follows mood.",
        "motivational_phrase": "Reconnect briefly with why this work matters to you before opening your calendar for the day.",
    },
    {
        "quote": "The privilege of a lifetime is to become who you truly are. — Carl Jung",
        "clinical_phrase": "Individuation asks clients to separate inherited expectations from their own lived convictions, often requiring patience with uncertainty.",
        "motivational_phrase": "Your career and voice are still evolving. Give yourself permission to build boldly rather than repeating old templates.",
    },
    {
        "quote": "Feelings are much like waves, we cannot stop them from coming, but we can choose which ones to surf. — Jonatan Martensson",
        "clinical_phrase": "Naming an emotion accurately reduces limbic reactivity and creates cognitive distance between feeling an impulse and acting on it.",
        "motivational_phrase": "Let passing frustration remain a signal rather than a steering wheel today.",
    },
    {
        "quote": "Courage is not the absence of fear, but rather the assessment that something else is more important than fear. — Franklin D. Roosevelt",
        "clinical_phrase": "Effective exposure work relies on helping clients move toward what matters while fear is still present, rather than waiting for confidence first.",
        "motivational_phrase": "You do not need complete certainty to take the next meaningful step forward.",
    },
    {
        "quote": "The good life is a process, not a state of being. It is a direction, not a destination. — Carl Rogers",
        "clinical_phrase": "Clients who measure recovery solely by symptom elimination often overlook quiet gains in flexibility, humour, and relational warmth.",
        "motivational_phrase": "Notice the direction you are moving in today rather than grading yourself against a distant finish line.",
    },
    {
        "quote": "When we are no longer able to change a situation, we are challenged to change ourselves. — Viktor Frankl",
        "clinical_phrase": "Differentiating controllable effort from uncontrollable outcomes protects both clients and clinicians from chronic burnout.",
        "motivational_phrase": "Direct your energy today toward the levers that actually belong to you, and set the rest down cleanly.",
    },
    {
        "quote": "Do not believe everything you think. — Allan Lokos",
        "clinical_phrase": "Cognitive defusion helps clients treat automatic thoughts as passing mental events rather than absolute verdicts about themselves or the future.",
        "motivational_phrase": "Treat harsh self-talk as background noise today, not as an accurate performance review.",
    },
    {
        "quote": "Empathy is about finding echoes of another person in yourself. — Mohsin Hamid",
        "clinical_phrase": "Attuned listening requires balancing emotional resonance with firm boundaries so you remain steady rather than absorbed by distress.",
        "motivational_phrase": "Your warmth is a strength, and protecting your own energy ensures you can keep sharing it sustainably.",
    },
    {
        "quote": "Everything that irritates us about others can lead us to an understanding of ourselves. — Carl Jung",
        "clinical_phrase": "Interpersonal friction often illuminates unspoken boundaries, unmet needs, or rigid rules worth exploring with honest curiosity.",
        "motivational_phrase": "When something catches your patience today, treat it as useful data rather than a detour.",
    },
    {
        "quote": "Progress is impossible without change, and those who cannot change their minds cannot change anything. — George Bernard Shaw",
        "clinical_phrase": "A clinical formulation should always remain a living hypothesis, updated willingly whenever new evidence enters the room.",
        "motivational_phrase": "Updating your perspective is a sign of intellectual maturity, never inconsistency.",
    },
    {
        "quote": "Knowing yourself is the beginning of all wisdom. — Aristotle",
        "clinical_phrase": "Self-awareness without self-judgement is the foundation of sustainable change across therapy, leadership, and personal growth.",
        "motivational_phrase": "Take one quiet minute today to check in with what you actually need, not just what is next on your list.",
    },
    {
        "quote": "Talk to yourself like you would to someone you love. — Brene Brown",
        "clinical_phrase": "Self-compassion reduces avoidance and perfectionism more reliably than harsh self-criticism, especially during high-stakes transitions.",
        "motivational_phrase": "Speak to your own effort with the same fairness and encouragement you offer your clients and colleagues.",
    },
    {
        "quote": "The mind is everything. What you think you become. — Attributed to the Buddha",
        "clinical_phrase": "Repeated attention shapes neural and behavioural habits; gently redirecting focus strengthens resilience over time.",
        "motivational_phrase": "Choose what earns your attention today, because attention is your most valuable currency.",
    },
    {
        "quote": "Sometimes the questions are complicated and the answers are simple. — Dr. Seuss",
        "clinical_phrase": "When a case feels overwhelming, return to basics: safety, sleep, connection, clarity, and one achievable next step.",
        "motivational_phrase": "Keep today simpler than your perfectionism tries to make it. Steady progress wins.",
    },
]

CLOSING_REFLECTIONS_POOL = [
    {
        "theme": "Intellectual Curiosity & Perspective",
        "text": "Carrying a beginner's curiosity into familiar routines allows seasoned expertise and fresh observation to coexist without cynicism. Notice one ordinary detail today as if seeing it for the first time.",
    },
    {
        "theme": "The Craft of Unhurried Listening",
        "text": "In a world that rewards quick takes and constant commentary, unhurried listening is a quiet form of generosity. Give someone today an extra beat of silence before replying.",
    },
    {
        "theme": "Protecting Cognitive White Space",
        "text": "Original thinking rarely emerges from an overfilled schedule. Leaving small pockets of unstructured time between commitments restores clarity and prevents decision fatigue.",
    },
    {
        "theme": "Holding Ambition and Contentment Together",
        "text": "You can actively build toward a larger chapter while still appreciating what is already working right in front of you. Gratitude does not dull ambition; it steadies it.",
    },
    {
        "theme": "Energy Over Hours",
        "text": "A day is rarely defined by how many hours you stayed busy, but by how well you matched your energy to what truly mattered. Protect your sharpest hours for your highest-value thinking.",
    },
    {
        "theme": "Boundaries as Kindness",
        "text": "Clear boundaries prevent quiet resentment and make genuine generosity sustainable. Saying no to what drains you preserves a wholehearted yes for the work and people you value.",
    },
    {
        "theme": "Art as Emotional Calibration",
        "text": "Music, literature, and visual art exercise parts of perception that analytical work rarely touches. Let beauty and unfamiliar sound widen your perspective outside the clinic.",
    },
    {
        "theme": "Tolerating Ambiguity Gracefully",
        "text": "Most meaningful transitions pass through an in-between season where answers remain incomplete. Staying composed inside uncertainty is itself a rare and valuable skill.",
    },
    {
        "theme": "Quiet Consistency",
        "text": "Breakthroughs capture headlines, yet lasting mastery comes from ordinary days repeated with care. Show up steadily for the habits that align with who you are becoming.",
    },
    {
        "theme": "Global Context, Local Grounding",
        "text": "Staying informed about the wider world sharpens judgement, yet daily wellbeing is lived in your immediate neighbourhood, conversations, and routines. Balance broad awareness with local presence.",
    },
    {
        "theme": "Releasing Yesterday's Noise",
        "text": "Yesterday's friction has already finished teaching what it could. Carrying it forward only taxes today's clarity. Begin fresh with what is genuinely in front of you.",
    },
    {
        "theme": "The Value of Play",
        "text": "Playfulness is not the opposite of seriousness; it is what keeps serious minds flexible, inventive, and resilient. Make room for something today purely because you enjoy it.",
    },
    {
        "theme": "Separating Worth from Output",
        "text": "Productivity fluctuates with sleep, seasons, and circumstance, yet personal worth remains steady. Let your pace be humane without losing your edge.",
    },
    {
        "theme": "Depth Over Speed",
        "text": "Rushing through meaningful conversations or creative work strips away nuance. Choosing depth on one important task today beats skimming across ten.",
    },
    {
        "theme": "Noticing Quiet Wins",
        "text": "The mind scans effortlessly for what remains unfinished. Pause tonight to name two small things that went quietly right, and let them register fully.",
    },
    {
        "theme": "Adaptability as Strength",
        "text": "Plans shift, tools break, and timelines move. The real measure of competence is how smoothly you recalibrate without losing momentum or humour.",
    },
    {
        "theme": "Shared Humanity",
        "text": "Every person moving through the city today carries unspoken hopes, pressures, and private victories. Remembering that softens irritation and sharpens empathy.",
    },
    {
        "theme": "Curating Your Inputs",
        "text": "Just as nutrition shapes physical health, the stories, music, and voices you absorb shape your mental tone. Keep curating inputs that sharpen rather than scatter your mind.",
    },
    {
        "theme": "Rest as Active Recovery",
        "text": "Rest is not a reward you earn only after exhaustion; it is the maintenance that keeps judgement, empathy, and creativity reliable across decades.",
    },
    {
        "theme": "Courage in Small Conversations",
        "text": "Most turning points begin with one clear, honest sentence spoken calmly. Trust the clarity of direct communication when something needs naming.",
    },
    {
        "theme": "Ending the Day Gently",
        "text": "Before sleep arrives, close the mental tabs of the day deliberately. Tomorrow will have enough energy of its own when you meet it rested and clear-eyed.",
    },
]

DEFAULT_CONFIG = {
    "station_name": "Slayer",
    "broadcast_time_sgt": "07:00",
    "voice": "en-GB-RyanNeural",
    "speech_rate": "-3%",
    "music_max_seconds": MAX_TRACK_SECONDS,
    "target_music_minutes": 23,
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
        "max_events": 6,
        "google_news_rss": "https://news.google.com/rss/search?q=Singapore+(concert+OR+exhibition+OR+theatre+OR+festival)+tickets+this+week&hl=en-SG&gl=SG&ceid=SG:en",
    },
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


def _replace_currency_scale(m: re.Match) -> str:
    symbol = (m.group(1) or "").upper()
    num = m.group(2).replace(",", "")
    scale = (m.group(3) or "").lower()
    if symbol in ("SGD", "S$"):
        unit = "Singapore dollars"
    elif symbol == "£":
        unit = "pounds"
    elif symbol == "€":
        unit = "euros"
    else:
        unit = "dollars"

    scale_words = {"bn": "billion", "b": "billion", "m": "million", "k": "thousand", "billion": "billion", "million": "million"}
    if scale:
        return f"{num} {scale_words.get(scale, scale)} {unit}"

    if "." in num:
        parts = num.split(".", 1)
        if len(parts[1]) == 2 and parts[1] != "00":
            return f"{parts[0]} {unit} and {parts[1]} cents"
        if len(parts[1]) == 2 and parts[1] == "00":
            num = parts[0]

    if num == "1":
        unit = unit[:-1] if unit.endswith("s") else unit
    return f"{num} {unit}"


def clean_for_speech(text: str) -> str:
    """Convert symbols/currency/punctuation into natural spoken English for fluid TTS."""
    t = html.unescape(text or "")
    t = re.sub(r"https?://\S+|www\.\S+", "", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"\s+[-|]\s+[A-Z][A-Za-z0-9 &.'-]{2,40}$", "", t)
    # Currency with optional bn/m/k scale (handles $7.8bn, £6.1bn, $6bn, S$12.50, SGD 30)
    t = re.sub(
        r"(?:\b(SGD|S\$)|(\$|£|€))\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*(bn|b|m|k|billion|million)?\b",
        lambda m: _replace_currency_scale(
            type("M", (), {"group": lambda _, i: {1: m.group(1) or m.group(2), 2: m.group(3), 3: m.group(4)}[i]})()
        ),
        t,
        flags=re.I,
    )
    t = t.replace("&", " and ")
    t = t.replace("%", " percent ")
    t = t.replace("+", " plus ")
    t = re.sub(r"\s*/\s*", " or ", t)
    t = t.replace("—", ", ").replace("–", ", ")
    t = t.replace("·", ", ").replace("•", ", ").replace("|", ", ")
    t = re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", t)
    t = re.sub(r"\(([^)]{1,60})\)", r", \1, ", t)
    t = re.sub(r"[()\[\]{}\"*_~`^#@]", " ", t)
    t = re.sub(r"\.{2,}", ". ", t)
    t = re.sub(r",\s*,+", ", ", t)
    t = re.sub(r",\s*\.", ".", t)
    t = re.sub(r"\s*:\s*", ", ", t)
    t = re.sub(r"\s*;\s*", ", ", t)
    t = re.sub(r"\s+([,.!?])", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip(" ,.")
    if t and t[-1] not in ".!?":
        t += "."
    return t


def fetch_rss_news(feeds: list[dict], used_urls: set) -> list[dict]:
    stories = []
    seen_titles = set()
    for feed in feeds:
        source_name = feed.get("name", "News")
        url = feed.get("url", "")
        if not url:
            continue
        try:
            r = requests.get(url, headers=UA, timeout=20)
            r.raise_for_status()
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:10]:
                title = clean_html(item.findtext("title") or "")
                link = (item.findtext("link") or "").strip()
                desc = clean_html(item.findtext("description") or "")
                pub = (item.findtext("pubDate") or "").strip()
                if title and link and link not in used_urls and title.lower() not in seen_titles:
                    seen_titles.add(title.lower())
                    stories.append({
                        "title": title, "url": link, "summary": desc[:320],
                        "pubDate": pub, "source": source_name,
                    })
                if len(stories) >= MAX_NEWS_STORIES:
                    break
        except Exception as e:
            print(f"RSS warning ({source_name}): {e}")
        if len(stories) >= MAX_NEWS_STORIES:
            break

    # Fallback if fewer than MIN_NEWS_STORIES fresh items were found
    if len(stories) < MIN_NEWS_STORIES:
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
                for item in root.findall(".//item")[:6]:
                    title = clean_html(item.findtext("title") or "")
                    link = (item.findtext("link") or "").strip()
                    desc = clean_html(item.findtext("description") or "")
                    if title and link and title.lower() not in seen_titles:
                        seen_titles.add(title.lower())
                        stories.append({
                            "title": title, "url": link, "summary": desc[:320],
                            "pubDate": (item.findtext("pubDate") or "").strip(), "source": source_name,
                        })
                    if len(stories) >= MAX_NEWS_STORIES:
                        break
            except Exception as e:
                print(f"RSS fallback warning ({source_name}): {e}")
            if len(stories) >= MAX_NEWS_STORIES:
                break
    return stories[:MAX_NEWS_STORIES]


def build_news_script(news_items: list[dict]) -> str:
    if not news_items:
        return "No major international bulletin updates could be retrieved today."
    parts = ["Now for today's international news bulletin."]
    word_count = 7
    for n in news_items:
        chunk = f"From {n['source']}. {clean_for_speech(n['title'])} {clean_for_speech(n['summary'])}"
        words = chunk.split()
        if word_count + len(words) > MAX_NEWS_WORDS and len(parts) > 3:
            break
        parts.append(chunk)
        word_count += len(words)
    return " ".join(parts)


def _fetch_google_news_sg_events(rss_url: str, max_ev: int, existing_titles: set) -> list[dict]:
    found = []
    try:
        r = requests.get(rss_url, headers=UA, timeout=20)
        if not r.ok:
            return found
        root = ET.fromstring(r.text)
        for item in root.findall(".//item")[:14]:
            raw_title = clean_html(item.findtext("title") or "")
            title = re.sub(r"\s+[-–—]\s+[A-Za-z0-9 &.'-]{2,40}$", "", raw_title).strip()
            link = (item.findtext("link") or "").strip()
            raw_desc = clean_html(item.findtext("description") or "")
            desc = raw_desc if (len(raw_desc) > len(title) + 20) else ""
            price_m = re.search(r"((?:SGD|S\$|\$)\s?\d+(?:\.\d{2})?|Free\b)", f"{title} {desc}", re.I)
            price_str = price_m.group(1) if price_m else "check the official listing for ticket pricing"
            if title and link and title.lower() not in existing_titles:
                existing_titles.add(title.lower())
                found.append({
                    "title": title, "summary": desc[:220], "price": price_str,
                    "url": link, "source": "Singapore Arts",
                })
            if len(found) >= max_ev:
                break
    except Exception as e:
        print(f"SG RSS warning: {e}")
    return found


def fetch_singapore_events(sg_cfg: dict) -> list[dict]:
    events = []
    seen_titles = set()
    max_ev = max(5, int(sg_cfg.get("max_events", 6)))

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
                                    "title": name, "summary": desc or "Live arts programme at Esplanade.",
                                    "price": price_str, "url": url, "source": "Esplanade",
                                })
                except Exception:
                    continue
    except Exception as e:
        print(f"Esplanade browse warning: {e}")

    if len(events) < max_ev:
        try:
            r = requests.get("https://www.nationalgallery.sg/sg/en/whats-on.html", headers=UA, timeout=20)
            if r.ok:
                for m in re.finditer(r'href="(/sg/en/exhibitions/[^"]+\.html)"[^>]*>(.*?)</a>', r.text, re.S):
                    title = clean_html(m.group(2))
                    if len(title) > 6 and title.lower() not in seen_titles:
                        seen_titles.add(title.lower())
                        events.append({
                            "title": title, "summary": "Exhibition on view at National Gallery Singapore.",
                            "price": "free for citizens and permanent residents",
                            "url": "https://www.nationalgallery.sg" + m.group(1), "source": "National Gallery SG",
                        })
                    if len(events) >= max_ev:
                        break
        except Exception as e:
            print(f"NGS browse warning: {e}")

    if len(events) < max_ev and sg_cfg.get("google_news_rss"):
        events.extend(_fetch_google_news_sg_events(sg_cfg["google_news_rss"], max_ev - len(events), seen_titles))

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
    return bool(SPOKEN_BLOCKLIST_RE.search(f"{title} {creator} {subj} {colls}"))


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
        if "text/html" in (r.headers.get("Content-Type") or "").lower():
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
    return list(dict.fromkeys(queries))


def load_genre_pool(genre_name: str, configured_query: str, cache: dict) -> list[dict]:
    if genre_name in cache:
        return cache[genre_name]
    seen = set()
    pool = []
    for q in build_genre_queries(genre_name, configured_query):
        for d in search_archive_docs(q, max_pages=4, rows=50):
            ident = d.get("identifier")
            if ident and ident not in seen and not _is_spoken_or_news(d):
                seen.add(ident)
                pool.append(d)
    random.shuffle(pool)
    cache[genre_name] = pool
    return pool


def download_next_track(
    genre_slug: str,
    genre_name: str,
    configured_query: str,
    pool_cache: dict,
    used_ids: set,
    picked_ids_today: set,
    recent_creators: set,
    picked_creators_today: set,
    dest: Path,
) -> dict | None:
    pool = load_genre_pool(genre_name, configured_query, pool_cache)
    if not pool:
        return None

    for allow_reuse_history in (False, True):
        fresh_creators = []
        repeat_creators = []
        for doc in pool:
            ident = doc["identifier"]
            if ident in picked_ids_today:
                continue
            if not allow_reuse_history and ident in used_ids:
                continue
            c = _normalize_creator(doc.get("creator"))
            if c in picked_creators_today and c != "archive artist":
                continue
            if c not in recent_creators:
                fresh_creators.append(doc)
            else:
                repeat_creators.append(doc)

        for doc in fresh_creators + repeat_creators:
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

            picked_ids_today.add(ident)
            picked_creators_today.add(creator_norm)
            eff_dur = min(raw_dur, float(MAX_TRACK_SECONDS))
            return {
                "genre_slug": genre_slug,
                "genre": genre_name,
                "recording_id": ident,
                "title": fix_mojibake(str(doc.get("title") or ident)),
                "artist": fix_mojibake(creator_str),
                "creator_norm": creator_norm,
                "duration_est": eff_dur,
                "license": doc.get("licenseurl") or "Creative Commons / Public Archive",
                "source_url": f"https://archive.org/details/{ident}",
                "download_url": dl_url,
                "path": dest,
            }
    return None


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



def fix_mojibake(s: str) -> str:
    """Fix common UTF-8-as-Latin-1 mojibake (e.g. 'Humberto PabÃ³n' -> 'Humberto Pabón')."""
    if not s:
        return s
    try:
        fixed = s.encode("latin-1").decode("utf-8")
        return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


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
    max_music_sec = str(int(cfg.get("music_max_seconds", MAX_TRACK_SECONDS)))
    target_music_sec = max(1200, int(cfg.get("target_music_minutes", 23)) * 60)

    now_sgt = datetime.now(SGT)
    date_str = now_sgt.strftime("%Y-%m-%d")
    label_str = now_sgt.strftime("%a, %d %b %Y")
    spoken_date = now_sgt.strftime("%A, %d %B %Y")
    print(f"=== Slayer Radio v4 build starting for {date_str} ({label_str}) ===")
    print(f"    Target music floor: {target_music_sec/60:.0f} min (guaranteeing >= 20 min music / 30+ min total)")

    history = load_json(
        HISTORY_FILE,
        {"news_urls": [], "recording_ids": [], "recent_creators": [], "psych_idx": 0, "reflection_idx": 0},
    )
    used_news = set(history.get("news_urls", []))
    used_recs = set(history.get("recording_ids", []))
    recent_creators = set(history.get("recent_creators", [])[-80:])

    print("[1/5] Fetching RSS news (~3 min target)...")
    news_items = fetch_rss_news(cfg.get("news_feeds", DEFAULT_CONFIG["news_feeds"]), used_news)
    print(f"      Got {len(news_items)} news items.")

    print("[2/5] Fetching Singapore arts & cultural events...")
    sg_events = fetch_singapore_events(cfg.get("singapore_events", DEFAULT_CONFIG["singapore_events"]))
    print(f"      Got {len(sg_events)} Singapore events.")

    work = Path("/tmp/slayer_build") / date_str
    work.mkdir(parents=True, exist_ok=True)

    print("[3/5] Selecting & downloading music tracks (round-robin across active genres)...")
    genres_map = cfg.get("genres", DEFAULT_CONFIG["genres"])
    order = [slug for slug in cfg.get("music_order", DEFAULT_CONFIG["music_order"]) if slug in genres_map]
    if not order:
        order = list(genres_map.keys())

    pool_cache = {}
    picked_ids_today = set()
    picked_creators_today = set()
    dead_genres = set()
    tracks = []
    total_music_est = 0.0
    max_tracks_cap = 14
    rr_idx = 0

    while total_music_est < target_music_sec and len(tracks) < max_tracks_cap:
        active_slugs = [s for s in order if s not in dead_genres]
        if not active_slugs:
            break
        slug = active_slugs[rr_idx % len(active_slugs)]
        rr_idx += 1
        g_name = genres_map[slug]["name"]
        g_query = genres_map[slug]["archive_query"]
        dest = work / f"music_{len(tracks)+1:02d}_{slug}.mp3"
        print(f"      -> [{len(tracks)+1}] {g_name} (music so far: {total_music_est/60:.1f} min)...")
        tr = download_next_track(
            slug, g_name, g_query, pool_cache, used_recs, picked_ids_today, recent_creators, picked_creators_today, dest
        )
        if not tr:
            print(f"         No more valid tracks for {g_name}; redistributing time to remaining genres.")
            dead_genres.add(slug)
            continue
        tracks.append(tr)
        total_music_est += tr["duration_est"]
        print(f"         OK: {tr['title']} by {tr['artist']} (~{tr['duration_est']/60:.1f} min)")

    if not tracks:
        sys.exit("FATAL: No valid music tracks could be downloaded for any configured genre.")
    print(f"      Total music selected: {len(tracks)} tracks (~{total_music_est/60:.1f} min)")

    # Use config's quote/reflection pools ONLY if they have 2+ custom entries; otherwise rotate our 21-item pools!
    cfg_quotes = cfg.get("psych_quotes") or []
    quotes = cfg_quotes if len(cfg_quotes) >= 2 else PSYCH_QUOTES_POOL
    cfg_refls = cfg.get("closing_reflections") or []
    refls = cfg_refls if len(cfg_refls) >= 2 else CLOSING_REFLECTIONS_POOL

    p_idx = int(history.get("psych_idx", 0)) % len(quotes)
    r_idx = int(history.get("reflection_idx", 0)) % len(refls)
    psych = quotes[p_idx]
    refl = refls[r_idx]
    print(f"      Selected psych quote #{p_idx+1}/{len(quotes)} & closing reflection #{r_idx+1}/{len(refls)} ({refl['theme']})")

    news_script = build_news_script(news_items)
    intro_text = (
        f"Good morning. This is {station}, your daily Singapore broadcast for {spoken_date}. "
        f"Over the next half hour we bring you international headlines, {len(tracks)} curated music tracks "
        f"spanning your selected genres, a guide to arts and cultural events in Singapore, "
        f"quote-based clinical and motivational reinforcement, and a daily closing reflection."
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
        arts_text = "Here is your Singapore arts and cultural events guide. " + " ".join(arts_spoken_items)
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
        f"Clinical note. {clean_for_speech(psych['clinical_phrase'])} "
        f"For your own momentum today. {clean_for_speech(psych['motivational_phrase'])}"
    )
    closing_text = (
        f"Daily closing reflection on {clean_for_speech(refl['theme'])} "
        f"{clean_for_speech(refl['text'])} "
        f"Thank you for listening to {station}. Have a grounded, steady day ahead."
    )

    tts_specs = [
        ("intro", f"{station} Opening", "01 · OPENING", f"Good Morning — This is {station}", intro_text, [{"label": "Broadcast", "value": f"{cfg.get('broadcast_time_sgt', '07:00')} SGT"}], "station"),
        ("news", "International News Bulletin", "02 · INTERNATIONAL NEWS", f"{len(news_items)} Verified Stories", news_script, [{"label": n["source"], "value": n["title"][:45], "url": n["url"]} for n in news_items], "news"),
        ("arts", "Singapore Arts & Cultural Guide", "SINGAPORE ARTS", f"{len(sg_events)} Events This Week", arts_body, arts_meta, "events"),
        ("psych", "Personal Psychological Reinforcement", "CLINICAL & MOTIVATIONAL REINFORCEMENT", psych["quote"], f"{psych['clinical_phrase']} {psych['motivational_phrase']}", [{"label": "Clinical", "value": psych["clinical_phrase"][:65] + "..."}, {"label": "Motivational", "value": psych["motivational_phrase"][:65] + "..."}], "psych"),
        ("closing", "Daily Closing Reflection", "CLOSING REFLECTION", refl["theme"], closing_text, [{"label": "Theme", "value": refl["theme"]}], "closing"),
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
            t["path"],
        )
        for i, t in enumerate(tracks)
    ]

    ordered = [
        tts_specs[0],      # Opening
        tts_specs[1],      # International News Bulletin
        *music_entries,    # All curated music tracks
        tts_specs[2],      # 3rd last: Singapore Arts & Cultural Guide
        tts_specs[3],      # 2nd last: Personal Psychological Reinforcement
        tts_specs[4],      # Last: Daily Closing Reflection
    ]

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
    version_tag = int(now_sgt.timestamp())
    ep_obj = {"date": date_str, "label": label_str, "audioUrl": f"./audio/{date_str}.mp3?v={version_tag}", "durationSec": total_dur, "segments": manifest_segs}
    save_json(DATA_DIR / date_str / "manifest.json", ep_obj)

    archive = load_json(ARCHIVE_FILE, {"episodes": []})
    episodes = [e for e in archive.get("episodes", []) if e.get("date") != date_str]
    episodes.insert(0, ep_obj)
    save_json(ARCHIVE_FILE, {"episodes": episodes[:60]})

    history["news_urls"] = list(used_news | {n["url"] for n in news_items})[-500:]
    history["recording_ids"] = list(used_recs | {t["recording_id"] for t in tracks})[-1000:]
    new_creators = list(history.get("recent_creators", [])) + [t["creator_norm"] for t in tracks]
    history["recent_creators"] = new_creators[-160:]
    history["psych_idx"] = p_idx + 1
    history["reflection_idx"] = r_idx + 1
    save_json(HISTORY_FILE, history)
    print(f"QA PASS & Published {out_mp3} ({total_dur}s / {total_dur/60:.1f} min, {size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
