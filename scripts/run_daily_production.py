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
        {"name": "BBC World",
