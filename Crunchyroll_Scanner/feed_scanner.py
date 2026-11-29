import os
import re
import sys
import time
import threading
import psycopg2
import requests
import schedule
from bs4 import BeautifulSoup
from datetime import datetime
from zoneinfo import ZoneInfo
from pydantic import BaseModel, Field
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from google import genai
from google.genai import types

# ─── CONFIGURATION & GLOBALS ──────────────────────────────────────────────────
CALENDAR_URL = "https://www.crunchyroll.com/releasecalendar"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK")
GEMINI_API_KEY = os.environ.get("CRUNCHYROLL_GEMINI_API_KEY")

# Primary model prioritizes high RPM/RPD quotas and low latency; fallback ensures availability
PRIMARY_MODEL = os.environ.get("CRUNCHYROLL_GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODELS = list(dict.fromkeys([PRIMARY_MODEL, "gemini-3.5-flash"]))

SEED_WATCHLIST = [
    "The Beginning After the End",
    "Classroom of the Elite",
    "MARRIAGETOXIN",
    "Witch Hat Atelier",
    "The Klutzy Class Monitor and the Girl with the Short Skirt",
    "Wistoria: Wand and Sword",
    "Snowball Earth",
    "That Time I Got Reincarnated as a Slime",
    "The Warrior Princess and the Barbaric King",
    "Reborn as a Vending Machine, I Now Wander the Dungeon",
    "Daemons of the Shadow Realm"
]


# ─── PYDANTIC SCHEMAS FOR GEMINI STRUCTURED OUTPUT ────────────────────────────
class MatchedRelease(BaseModel):
    watchlist_name: str = Field(
        description="The exact matching title from the provided watchlist."
    )
    calendar_title: str = Field(
        description="The full show title as displayed on the Crunchyroll calendar."
    )
    episode_info: str = Field(
        description="Normalized episode string without season number, e.g., 'Episode 10', 'Episodes 1-2', or 'New Drop'."
    )
    weekday_index: int = Field(
        description="Day of the week the release falls on: 0=Monday, 1=Tuesday, 2=Wednesday, 3=Thursday, 4=Friday, 5=Saturday, 6=Sunday."
    )
    date_label: str = Field(
        description="The date or day header shown on the calendar section (e.g., 'Sunday', 'Nov 29', 'TODAY')."
    )


class CalendarExtraction(BaseModel):
    matches: list[MatchedRelease] = Field(
        default_factory=list,
        description="All English-dubbed releases in the target date window that match the provided watchlist."
    )


# ─── GEMINI CLIENT WITH RETRY & FALLBACK ──────────────────────────────────────
def generate_with_reliability(contents: str, schema=None, temperature: float = 0.1):
    """
    Calls Gemini using the dedicated Crunchyroll API key with exponential backoff
    for 429/503 transient errors and automatic model fallback.
    """
    if not GEMINI_API_KEY:
        print("⚠️ Missing CRUNCHYROLL_GEMINI_API_KEY environment variable.")
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    config_kwargs = {"temperature": temperature}
    if schema is not None:
        config_kwargs["response_mime_type"] = "application/json"
        config_kwargs["response_schema"] = schema

    config = types.GenerateContentConfig(**config_kwargs)

    for model_name in FALLBACK_MODELS:
        for attempt in range(3):
            try:
                return client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
            except Exception as e:
                err_str = str(e)
                is_transient = any(code in err_str for code in ("429", "503", "500", "RESOURCE_EXHAUSTED", "UNAVAILABLE"))
                if is_transient and attempt < 2:
                    wait_sec = 5 * (3 ** attempt)  # 5s, 15s
                    print(f"⏳ Gemini ({model_name}) busy/rate-limited (attempt {attempt + 1}/3). Retrying in {wait_sec}s...")
                    time.sleep(wait_sec)
                else:
                    print(f"⚠️ Gemini model {model_name} failed: {e}")
                    break

    return None


# ─── DATABASE OPERATIONS ──────────────────────────────────────────────────────
def get_db_connection():
    """Attempts to connect to PostgreSQL, retrying if the database is still booting up."""
    retries = 5
    delay = 3

    for i in range(retries):
        try:
            return psycopg2.connect(
                host=os.environ.get("POSTGRES_HOST"),
                database=os.environ.get("POSTGRES_DB"),
                user=os.environ.get("POSTGRES_USER"),
                password=os.environ.get("POSTGRES_PASSWORD")
            )
        except psycopg2.OperationalError as e:
            if i < retries - 1:
                print(f"⏳ PostgreSQL isn't ready yet (Attempt {i + 1}/{retries}). Retrying in {delay}s...")
                time.sleep(delay)
            else:
                raise e


def init_db():
    """Initializes tracking tables and ensures required columns exist."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS watchlist_schedule (
            anime_name TEXT PRIMARY KEY,
            expected_weekday INTEGER,
            last_seen_date TEXT
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS watch_history (
            anime_name TEXT PRIMARY KEY,
            status TEXT,
            user_rating TEXT,
            current_episode INTEGER DEFAULT 0,
            total_episodes INTEGER DEFAULT 0
        )
    ''')

    cursor.execute("ALTER TABLE watch_history ADD COLUMN IF NOT EXISTS current_episode INTEGER DEFAULT 0;")
    cursor.execute("ALTER TABLE watch_history ADD COLUMN IF NOT EXISTS total_episodes INTEGER DEFAULT 0;")

    cursor.execute("SELECT COUNT(*) FROM watch_history")
    if cursor.fetchone()[0] == 0:
        print("🌱 Seeding watch_history table...")
        for anime in SEED_WATCHLIST:
            cursor.execute('''
                INSERT INTO watch_history (anime_name, status, user_rating, current_episode, total_episodes)
                VALUES (%s, 'Watching', 'Liked', 0, 0)
                ON CONFLICT (anime_name) DO NOTHING
            ''', (anime,))

    conn.commit()
    conn.close()
    print("💾 Database initialized and synced successfully.")


def get_scan_targets():
    """Fetches all anime names from the database that require active scanning ('Watching' + 'Dormant')."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT anime_name FROM watch_history WHERE status IN ('Watching', 'Dormant')")
    scan_shows = [row[0] for row in cursor.fetchall()]
    conn.close()
    return scan_shows


def get_active_watching_list():
    """Fetches ONLY the shows currently marked 'Watching' for missing schedule verification."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT anime_name FROM watch_history WHERE status = 'Watching'")
    active_shows = [row[0] for row in cursor.fetchall()]
    conn.close()
    return active_shows


def process_episode_drop(anime_name, weekday_idx, episode_string):
    """
    Updates the schedule, promotes Dormant shows to Watching,
    and safely increments total_episodes using a daily date gate.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    today_str = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

    cursor.execute("SELECT last_seen_date FROM watchlist_schedule WHERE anime_name = %s", (anime_name,))
    row = cursor.fetchone()

    if row and row[0] == today_str:
        conn.close()
        return

    cursor.execute('''
        INSERT INTO watchlist_schedule (anime_name, expected_weekday, last_seen_date)
        VALUES (%s, %s, %s)
        ON CONFLICT(anime_name) DO UPDATE SET
            expected_weekday = excluded.expected_weekday,
            last_seen_date = excluded.last_seen_date
    ''', (anime_name, weekday_idx, today_str))

    nums = [int(n) for n in re.findall(r'\d+', episode_string)]

    if nums:
        ep_max = max(nums)
        cursor.execute('''
            UPDATE watch_history 
            SET status = 'Watching', 
                total_episodes = GREATEST(total_episodes, %s)
            WHERE anime_name = %s
        ''', (ep_max, anime_name))
    else:
        cursor.execute('''
            UPDATE watch_history 
            SET status = 'Watching', 
                total_episodes = total_episodes + 1
            WHERE anime_name = %s
        ''', (anime_name,))

    conn.commit()
    conn.close()


def check_missing_schedules(found_titles, current_weekday):
    """Compares database schedules against what actually aired today to detect anomalies."""
    active_watchlist = get_active_watching_list()

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT anime_name FROM watchlist_schedule WHERE expected_weekday = %s", (current_weekday,))
    scheduled_shows = [row[0] for row in cursor.fetchall()]
    conn.close()

    missing_alerts = []
    for show in scheduled_shows:
        if show not in found_titles and show in active_watchlist:
            missing_alerts.append(f"- {show} was scheduled to have an episode today but no episodes found.")

    return missing_alerts


def get_smart_recommendation(active_drops):
    """
    Checks if a recommendation is needed based on active drops and pending queue.
    If needed, queries Gemini and automatically inserts the suggestion into the database.
    """
    if not GEMINI_API_KEY:
        print("⚠️ Warning: Skipping AI recommendation. Missing CRUNCHYROLL_GEMINI_API_KEY.")
        return None

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) FROM watch_history WHERE status = 'Pending'")
    pending_count = cursor.fetchone()[0]

    if active_drops >= 2 or pending_count >= 3:
        conn.close()
        return None

    print(f"Quiet night ({active_drops} drops) and only {pending_count} pending shows. Asking Gemini...")

    cursor.execute("SELECT anime_name FROM watch_history WHERE status IN ('Watching', 'Dormant', 'Completed') OR user_rating = 'Liked'")
    liked_shows = [row[0] for row in cursor.fetchall()]

    cursor.execute("SELECT anime_name FROM watch_history WHERE user_rating = 'Disliked' OR status = 'Pending'")
    excluded_shows = [row[0] for row in cursor.fetchall()]

    user_style_prompt = (
        "I enjoy action, fantasy, progression systems, and well-animated combat. "
        "I prefer anime that has comedy mixed in. "
        "I do not like anime that has strong mature themes. "
        "I only want age range 16+ and under via the German rating system. "
        "I like any anime with aviation mixed in. "
        "I do not like anime with a lot of gore. "
        "I do not like bittersweet anime. "
        "I do like rom com but it has to lean more on the comedy. "
        "I do not like shows with excessive fan service. "
        "I do not like shows that lean heavy on the harem story type. "
        "I will tolerate shows with very mild fan service or harem elements, especially if they are for comedic effect."
    )

    prompt = f"""
    You are an expert anime recommendation engine.
    My preferences: {user_style_prompt}
    Shows I like/know: {', '.join(liked_shows) if liked_shows else 'None'}
    DO NOT SUGGEST THESE: {', '.join(excluded_shows) if excluded_shows else 'None'}
    
    Recommend exactly ONE English-dubbed anime on Crunchyroll I haven't watched.
    Your response must be ONLY the exact title of the anime. No formatting, no quotes, no explanations.
    """

    response = generate_with_reliability(contents=prompt, temperature=0.4)
    if response and response.text:
        suggested_title = response.text.strip().strip('"').strip("'")
        if suggested_title:
            print(f"🧠 Gemini suggested: {suggested_title}. Adding to Pending queue...")
            cursor.execute('''
                INSERT INTO watch_history (anime_name, status, user_rating, current_episode, total_episodes)
                VALUES (%s, 'Pending', 'Neutral', 0, 0)
                ON CONFLICT (anime_name) DO NOTHING
            ''', (suggested_title,))
            conn.commit()
            conn.close()
            return f"**New Suggestion Added to Pending:** {suggested_title}"

    conn.close()
    return None


# ─── BROWSER RENDERING, HTML SANITIZATION & AI PARSER ─────────────────────────
def fetch_rendered_calendar_html(url: str) -> str | None:
    """
    Launches headless Chromium via Playwright to render Crunchyroll's React
    Release Calendar in US Eastern Time and returns the hydrated HTML.
    """
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()

            # Block heavy media/fonts to speed up rendering and keep RAM low on the Pi
            page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("image", "media", "font")
                else route.continue_(),
            )

            page.goto(url, wait_until="domcontentloaded", timeout=30000)

            try:
                page.wait_for_selector('[data-t="series-page-link"]', timeout=20000)
                # Brief settle time so all day sections and language badges finish hydrating
                page.wait_for_timeout(1500)
            except PlaywrightTimeoutError:
                print("⚠️ Timed out waiting for release cards to hydrate; capturing available DOM.")

            html = page.content()
            browser.close()
            return html
    except Exception as e:
        print(f"❌ Playwright failed to render calendar: {e}")
        return None


def sanitize_calendar_html(raw_html: str) -> str:
    """
    Strips scripts, styles, and noisy CSS classes while preserving semantic layout,
    text, data-t attributes, aria-labels, and SVG microphone icon markers.
    """
    soup = BeautifulSoup(raw_html, "html.parser")

    for tag in soup(["script", "style", "noscript", "iframe", "header", "footer", "nav", "img", "meta", "link"]):
        tag.decompose()

    # Preserve <svg> presence as a lightweight marker so Gemini sees the dub microphone icon
    for svg in soup.find_all("svg"):
        svg.replace_with(" [ICON] ")

    root = soup.find("main") or soup.body or soup
    allowed_attrs = {"datetime", "aria-label", "title", "data-t"}

    for tag in root.find_all(True):
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in allowed_attrs}

    cleaned = str(root)
    cleaned = re.sub(r'\s+', ' ', cleaned)
    return cleaned


def parse_calendar_with_gemini(cleaned_html: str, scan_watchlist: list[str], now_local: datetime) -> list[MatchedRelease]:
    """Uses Gemini Structured Outputs to extract matching English-dubbed drops from the calendar."""
    today_date = now_local.strftime("%Y-%m-%d")
    today_md = f"{now_local.month}/{now_local.day}"
    today_month_abbr = now_local.strftime("%b %d")  # e.g., "Nov 29"
    today_name = now_local.strftime("%A")
    today_idx = now_local.weekday()

    watchlist_formatted = "\n".join(f"- {title}" for title in scan_watchlist)

    prompt = f"""
    You are parsing the rendered Crunchyroll Release Calendar HTML to find English-dubbed episode releases.

    Current Context:
    - Today's Date: {today_date} ({today_month_abbr} / {today_md})
    - Today's Day of Week: {today_name} (weekday_index = {today_idx}, where 0=Monday, 1=Tuesday, 2=Wednesday, 3=Thursday, 4=Friday, 5=Saturday, 6=Sunday)
    - Target Date Window: ONLY extract releases airing today ({today_name}, {today_month_abbr}, {today_md}, or 'TODAY'). Ignore other days of the week.

    Watchlist to Match Against:
    {watchlist_formatted}

    Extraction Rules:
    1. Only include releases that have an English Dub. On Crunchyroll's redesigned calendar cards, dubbed audio languages appear in `aria-label` (e.g., 'Audio languages: EN' or 'Audio languages: EN, DE...') and as uppercase codes next to a microphone icon marker (e.g., 'EN [ICON]' or 'EN, DE, ... +11 [ICON]'). Ignore cards that do not list 'EN' in their audio languages.
    2. Only include releases that match one of the shows in the "Watchlist to Match Against" (allow minor punctuation or season subtitle differences, and set `watchlist_name` to the exact string from the watchlist).
    3. Normalize `episode_info` strictly as 'Episode <number>' (e.g., convert 'S1: 10' or 'Season 1, episode 10' to 'Episode 10', and 'S2: 1' to 'Episode 1'—never include the season number, or use 'New Drop' if no episode number is listed).
    4. Set `weekday_index` to {today_idx} for today's releases.

    Cleaned Calendar HTML:
    {cleaned_html}
    """

    print(f"🧠 Sending cleaned calendar ({len(cleaned_html):,} chars) to Gemini ({PRIMARY_MODEL})...")
    response = generate_with_reliability(contents=prompt, schema=CalendarExtraction, temperature=0.0)

    if not response or not response.text:
        print("❌ Gemini returned an empty response for calendar extraction.")
        return []

    try:
        parsed = CalendarExtraction.model_validate_json(response.text)
        return parsed.matches
    except Exception as e:
        print(f"❌ Failed to validate Gemini structured output: {e}")
        return []


# ─── MAIN SCRAPER ENGINE ──────────────────────────────────────────────────────
def scan_live_calendar():
    init_db()

    scan_watchlist = get_scan_targets()
    active_watching = get_active_watching_list()

    if not scan_watchlist:
        print("ℹ️ No 'Watching' or 'Dormant' shows in database. Skipping scan.")
        return

    print("🛰️ Rendering Crunchyroll Release Calendar with headless Chromium...")
    raw_html = fetch_rendered_calendar_html(CALENDAR_URL)
    if not raw_html:
        return

    cleaned_html = sanitize_calendar_html(raw_html)
    if len(cleaned_html) < 2000:
        print(f"⚠️ Warning: Rendered calendar HTML is unexpectedly small ({len(cleaned_html)} chars). Page may not have finished loading.")
        return

    now_local = datetime.now(ZoneInfo("America/New_York"))
    print(f"📅 Evaluating releases for {now_local.strftime('%A %Y-%m-%d')}...\n")

    extracted_matches = parse_calendar_with_gemini(cleaned_html, scan_watchlist, now_local)

    matched_drops = []
    found_titles_today = set()

    for item in extracted_matches:
        matched_watchlist_name = next(
            (anime for anime in scan_watchlist if anime.lower() == item.watchlist_name.lower()),
            None
        )
        if not matched_watchlist_name:
            continue

        process_episode_drop(matched_watchlist_name, item.weekday_index, item.episode_info)

        if item.weekday_index == now_local.weekday() and matched_watchlist_name in active_watching:
            found_titles_today.add(matched_watchlist_name)

        clean_entry = (item.calendar_title, item.episode_info)
        if clean_entry not in matched_drops:
            print(f"   🎯 MATCH: {item.calendar_title} ({item.episode_info})")
            matched_drops.append(clean_entry)

    print("\n" + "=" * 50 + "\n")

    # 1. Process schedule anomalies for the day
    missing_alerts = check_missing_schedules(found_titles_today, now_local.weekday())

    # 2. Evaluate need for a new recommendation (single call when quiet)
    recommendation_line = get_smart_recommendation(len(matched_drops))

    # 3. Deliver structured message out to Discord
    if matched_drops or missing_alerts or recommendation_line:
        print("Updates detected. Routing to Discord...")
        send_discord_notification(matched_drops, missing_alerts, recommendation_line)
    else:
        print("Scan complete. No active drops, alerts, or suggestions today.")


# ─── NOTIFICATION DISPATCH ────────────────────────────────────────────────────
def send_discord_notification(matches_list, alerts_list, recommendation_str=None):
    if not DISCORD_WEBHOOK_URL:
        print("⚠️ Warning: Discord notification skipped. Missing DISCORD_WEBHOOK variable.")
        return

    message_lines = []

    if matches_list:
        message_lines.append("Daily Dub Anime Drops")
        for title, episode in matches_list:
            message_lines.append(f"- {title}: {episode}")

    if alerts_list:
        if message_lines:
            message_lines.append("")
        message_lines.append("⚠️ Missed Schedule Alerts")
        message_lines.extend(alerts_list)

    if recommendation_str:
        if message_lines:
            message_lines.append("")
        message_lines.append(recommendation_str)

    message_content = "\n".join(message_lines)

    try:
        response = requests.post(DISCORD_WEBHOOK_URL, json={"content": message_content}, timeout=15)
        if response.status_code == 204:
            print("Discord message delivered successfully!")
        else:
            print(f"Discord returned error status code: {response.status_code}")
    except Exception as e:
        print(f"Failed to dispatch web request to Discord: {e}")


def run_anime_pipeline():
    print("🚀 Initiating Crunchyroll schedule evaluation...")
    scan_live_calendar()


def anime_scheduler_worker():
    schedule.every().day.at("17:00").do(run_anime_pipeline)

    print("⏰ Crunchyroll Tracker online. Awaiting 17:00 window...")
    while True:
        schedule.run_pending()
        time.sleep(1)


if __name__ == "__main__":
    if len(sys.argv) > 1 or os.environ.get("MANUAL_TRIGGER") == "true":
        scan_live_calendar()
    else:
        t = threading.Thread(target=anime_scheduler_worker, daemon=True)
        t.start()
        t.join()