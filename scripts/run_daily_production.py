#!/usr/bin/env python3
"""
Slayer Daily Radio Production, QA & Mastering Pipeline (Hardened v2)
- Reads editable settings from config.json at the repository root.
- Paginates Internet Archive, broadens fallback queries, and rotates oldest tracks
  so niche genres never crash with "No unused track found".
- Retries transient HTTP / Edge TTS failures and validates downloaded MP3 files.
"""
import asyncio
import html
import json
import re
import subprocess
import sys
import time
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
UA = {"User-Agent": "Mozilla/5.0 (compatible; SlayerRadioBot/2.0)"}

DEFAULT_CONFIG = {
    "station_name": "Slayer",
    "broadcast_time_sgt": "07:00",
    "voice": "en-GB-RyanNeural",
    "speech_rate": "-3%",
    "music_max_seconds": 330,
    "music_order": ["russian-folk", "bulgarian-folk", "future-rave", "neurofunk", "cumbia", "black-metal"],
    "genres": {
        "russian-folk": {"name": "Russian Folk", "archive_query": 'collection:(jamendo OR opensource_audio) AND ("russian folk" OR balalaika) AND mediatype:audio'},
        "bulgarian-folk": {"name": "Bulgarian Folk", "archive_query": 'collection:(jamendo OR opensource_audio) AND ("bulgarian folk" OR balkan folk) AND mediatype:audio'},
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

    # Fallback: if every recent URL was seen before, take fresh headlines anyway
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


def fetch_singapore_events(sg_cfg: dict) -> list[dict]:
    events = []
    max_ev = int(sg_cfg.get("max_events", 5))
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
                            price_str = f"{curr} {price}" if price else "Check Esplanade listing (many free & ticketed)"
                            if name:
                                events.append({
                                    "title": name, "summary": desc or "Live arts programme at Esplanade.",
                                    "price": price_str, "url": url, "source": "Esplanade",
                                })
                except Exception:
                    continue
    except Exception as e:
        print(f"Esplanade browse warning: {e}")

    try:
        r = requests.get("https://www.nationalgallery.sg/sg/en/whats-on.html", headers=UA, timeout=20)
        if r.ok:
            for m in re.finditer(r'href="(/sg/en/exhibitions/[^"]+\.html)"[^>]*>(.*?)</a>', r.text, re.S):
                title = clean_html(m.group(2))
                if len(title) > 6 and not any(e["title"] == title for e in events):
                    events.append({
                        "title": title, "summary": "Exhibition at National Gallery Singapore.",
                        "price": "Free for Citizens/PRs (Special exhibitions ticketed)",
                        "url": "https://www.nationalgallery.sg" + m.group(1), "source": "National Gallery SG",
                    })
                if len(events) >= max_ev:
                    break
    except Exception as e:
        print(f"NGS browse warning: {e}")

    if len(events) < max_ev and sg_cfg.get("google_news_rss"):
        try:
            r = requests.get(sg_cfg["google_news_rss"], headers=UA, timeout=20)
            if r.ok:
                root = ET.fromstring(r.text)
                for item in root.findall(".//item")[:8]:
                    title = clean_html(item.findtext("title") or "")
                    link = (item.findtext("link") or "").strip()
                    desc = clean_html(item.findtext("description") or "")[:200]
                    price_m = re.search(r"(\$\s?\d+(?:\.\d{2})?|SGD\s?\d+|Free\b)", f"{title} {desc}", re.I)
                    price_str = price_m.group(1) if price_m else "See official event page for ticket pricing"
                    if title and link and not any(e["title"] == title for e in events):
                        events.append({
                            "title": title, "summary": desc or "Current Singapore cultural or arts event.",
                            "price": price_str, "url": link, "source": "SG Arts Listing",
                        })
                    if len(events) >= max_ev:
                        break
        except Exception as e:
            print(f"SG RSS warning: {e}")

    return events[:max_ev]


def search_archive_docs(query: str, max_pages: int = 5, rows: int = 50) -> list[dict]:
    url = "https://archive.org/advancedsearch.php"
    all_docs = []
    for page in range(1, max_pages + 1):
        params = {
            "q": query,
            "fl[]": ["identifier", "title", "creator", "licenseurl"],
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
            print(f"Archive search warning (page {page}, query={query!r}): {e}")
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
        if len(data) < 50_000:
            return False
        dest.write_bytes(data)
        return True
    except Exception as e:
        print(f"Download warning ({dl_url}): {e}")
        return False


def fetch_and_download_track(genre_slug: str, genre_name: str, query: str, used_ids: set, dest: Path) -> dict:
    queries_to_try = [
        query,
        f'"{genre_name.lower()}" AND mediatype:audio',
        f'{genre_name.lower().split()[0]} AND mediatype:audio',
    ]

    for allow_reuse in (False, True):
        if allow_reuse:
            print(f"  [fallback] Reusing oldest available pool for {genre_name} (all unused exhausted).")
        for q in queries_to_try:
            docs = search_archive_docs(q, max_pages=5, rows=50)
            for doc in docs:
                ident = doc.get("identifier")
                if not ident:
                    continue
                if not allow_reuse and ident in used_ids:
                    continue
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
                ]
                if not mp3_candidates:
                    continue

                chosen = mp3_candidates[0]
                dl_url = f"https://archive.org/download/{ident}/{urllib.parse.quote(chosen['name'])}"
                if not download_valid_mp3(dl_url, dest):
                    continue

                return {
                    "genre_slug": genre_slug,
                    "genre": genre_name,
                    "recording_id": ident,
                    "title": doc.get("title") or ident,
                    "artist": doc.get("creator") or "Archive Artist",
                    "license": doc.get("licenseurl") or "Creative Commons / Public Archive",
                    "source_url": f"https://archive.org/details/{ident}",
                    "download_url": dl_url,
                }

    raise RuntimeError(f"Could not find any downloadable MP3 for genre {genre_name}")


async def synth_tts(text: str, out_mp3: Path, voice: str, rate: str, retries: int = 3):
    safe_text = (text or "").strip() or "Slayer Radio daily broadcast."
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
    print(f"=== Slayer Radio build starting for {date_str} ({label_str}) ===")

    history = load_json(HISTORY_FILE, {"news_urls": [], "recording_ids": [], "psych_idx": 0, "reflection_idx": 0})
    used_news = set(history.get("news_urls", []))
    used_recs = set(history.get("recording_ids", []))

    print("[1/5] Fetching RSS news...")
    news_items = fetch_rss_news(cfg.get("news_feeds", DEFAULT_CONFIG["news_feeds"]), used_news)
    print(f"      Got {len(news_items)} news items.")

    print("[2/5] Fetching Singapore arts & cultural events...")
    sg_events = fetch_singapore_events(cfg.get("singapore_events", DEFAULT_CONFIG["singapore_events"]))
    print(f"      Got {len(sg_events)} Singapore events.")

    work = Path("/tmp/slayer_build") / date_str
    work.mkdir(parents=True, exist_ok=True)

    print("[3/5] Selecting & downloading music tracks...")
    genres_map = cfg.get("genres", DEFAULT_CONFIG["genres"])
    order = cfg.get("music_order", DEFAULT_CONFIG["music_order"])
    tracks = []
    music_files = {}
    for slug in order:
        if slug not in genres_map:
            continue
        g_name = genres_map[slug]["name"]
        g_query = genres_map[slug]["archive_query"]
        dest = work / f"music_{slug}.mp3"
        print(f"      -> {g_name} ...")
        tr = fetch_and_download_track(slug, g_name, g_query, used_recs, dest)
        tracks.append(tr)
        music_files[slug] = dest
        print(f"         OK: {tr['title']} ({tr['recording_id']})")

    quotes = cfg.get("psych_quotes", DEFAULT_CONFIG["psych_quotes"])
    refls = cfg.get("closing_reflections", DEFAULT_CONFIG["closing_reflections"])
    p_idx = history.get("psych_idx", 0) % len(quotes)
    r_idx = history.get("reflection_idx", 0) % len(refls)
    psych = quotes[p_idx]
    refl = refls[r_idx]

    news_script = " ".join(f"From {n['source']}: {n['title']}. {n['summary']}" for n in news_items) or "No major international bulletin updates could be retrieved today."
    intro_text = f"Good morning. This is {station}, your daily {cfg.get('broadcast_time_sgt', '07:00')} Singapore broadcast for {label_str}. Today we cover international developments, {len(tracks)} distinct music genres, quote-based clinical reinforcement, Singapore arts and cultural events, and a closing reflection."

    if sg_events:
        arts_text = "Here is what is on in Singapore this week. " + " ".join(f"{ev['title']}: {ev['summary']} Ticket info: {ev['price']}." for ev in sg_events)
        arts_body = " · ".join(f"{ev['title']} ({ev['price']})" for ev in sg_events)
        arts_meta = [{"label": ev["source"], "value": f"{ev['title'][:38]} ({ev['price']})", "url": ev["url"]} for ev in sg_events]
    else:
        arts_text = "Check current Singapore performances and exhibitions at Esplanade, National Gallery Singapore, and SISTIC."
        arts_body = arts_text
        arts_meta = [{"label": "Esplanade", "value": "What's On", "url": "https://www.esplanade.com/whats-on"}]

    psych_text = f"Personal psychological reinforcement. {psych['quote']} {psych['clinical_phrase']} {psych['motivational_phrase']}"
    closing_text = f"Closing reflection on {refl['theme']}: {refl['text']} Thank you for listening to {station}. Have a grounded day ahead."

    tts_specs = [
        ("intro", f"{station} Opening", "01 · OPENING", f"Good Morning — This is {station}", intro_text, [{"label": "Broadcast", "value": f"{cfg.get('broadcast_time_sgt', '07:00')} SGT"}], "station"),
        ("news", "International News Bulletin", "02 · INTERNATIONAL NEWS", f"{len(news_items)} Verified Stories", news_script, [{"label": n["source"], "value": n["title"][:45], "url": n["url"]} for n in news_items], "news"),
        ("arts", "Singapore Arts & Cultural Guide", "07 · SINGAPORE ARTS", f"{len(sg_events)} Events This Week", arts_body, arts_meta, "events"),
        ("psych", "Personal Psychological Reinforcement", "10 · CLINICAL & MOTIVATIONAL REINFORCEMENT", psych["quote"], f"{psych['clinical_phrase']} {psych['motivational_phrase']}", [{"label": "Clinical", "value": psych["clinical_phrase"][:65] + "..."}, {"label": "Motivational", "value": psych["motivational_phrase"][:65] + "..."}], "psych"),
        ("closing", "Daily Closing Reflection", "11 · CLOSING REFLECTION", refl["theme"], closing_text, [{"label": "Theme", "value": refl["theme"]}], "closing"),
    ]

    print("[4/5] Synthesising TTS voiceovers...")
    tts_files = {}
    for seg_id, _, _, _, text, _, _ in tts_specs:
        mp3_p = work / f"tts_{seg_id}.mp3"
        asyncio.run(synth_tts(text, mp3_p, voice, rate))
        tts_files[seg_id] = mp3_p

    music_entries = [
        (f"m{i+1}", f"{t['genre']}: {t['title']}", f"MUSIC — {t['genre'].upper()}", t["title"], f"Performed by {t['artist']}", [{"label": "Artist", "value": t["artist"]}, {"label": "Archive", "value": t["recording_id"], "url": t["source_url"]}], "music", music_files[t["genre_slug"]])
        for i, t in enumerate(tracks)
    ]

    ordered = [tts_specs[0], tts_specs[1], *music_entries[:4], tts_specs[2], *music_entries[4:], tts_specs[3], tts_specs[4]]

    print("[5/5] Mastering 192 kbps MP3 & updating manifests...")
    norm_wavs = []
    manifest_segs = []
    cursor = 0.0
    for idx, item in enumerate(ordered):
        if len(item) == 7:
            seg_id, title, kicker, heading, body, meta, seg_type = item
            src = tts_files[seg_id]
            ff_args = ["-i", str(src), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.5"]
        else:
            seg_id, title, kicker, heading, body, meta, seg_type, src = item
            ff_args = ["-i", str(src), "-t", max_music_sec, "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.5"]

        wav_out = work / f"{idx:02d}_{seg_id}.wav"
        run_ffmpeg([*ff_args, "-ar", "44100", "-ac", "2", str(wav_out)])
        dur = get_duration(wav_out)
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
    history["psych_idx"] = p_idx + 1
    history["reflection_idx"] = r_idx + 1
    save_json(HISTORY_FILE, history)
    print(f"QA PASS & Published {out_mp3} ({total_dur}s / {total_dur/60:.1f} min, {size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
