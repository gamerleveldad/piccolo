import os
import re
import sys
import time
import uuid
import threading
import psycopg2
import requests
import schedule
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from google import genai
from google.genai import types

# ─── CONFIGURATION & GLOBALS ──────────────────────────────────────────────────
CR_TOKEN_URL = "https://www.crunchyroll.com/auth/v1/token"
CR_BROWSE_URL = "https://www.crunchyroll.com/content/v2/discover/browse"
CR_BASIC_AUTH = "Basic bm9haWhkZXZtXzZpeWcwYThsMHE6"

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK")
GEMINI_API_KEY = os.environ.get("CRUNCHYROLL_GEMINI_API_KEY")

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


# ─── GEMINI CLIENT WITH RETRY & FALLBACK ──────────────────────────────────────
def generate_with_reliability(contents: str, temperature: float = 0.4):
    """
    Calls Gemini using the dedicated Crunchyroll API key with exponential backoff
    for transient 429/503 errors and automatic model fallback.
    """
    if not GEMINI_API_KEY:
        print("⚠️ Missing CRUNCHYROLL_GEMINI_API_KEY environment variable.")
        return None

    client = genai.Client(api_key=GEMINI_API_KEY)
    config = types.GenerateContentConfig(temperature=temperature)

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


def process_episode_drop(anime_name, weekday_idx, episode_string, explicit_ep_num=None):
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

    ep_max = explicit_ep_num
    if ep_max is None:
        nums = [int(n) for n in re.findall(r'\d+', episode_string)]
        ep_max = max(nums) if nums else None

    if ep_max is not None and ep_max > 0:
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


# ─── CRUNCHYROLL DISCOVER API CLIENT ──────────────────────────────────────────
def fetch_recent_crunchyroll_episodes(now_local: datetime) -> list[dict] | None:
    """
    Authenticates anonymously against Crunchyroll's web auth endpoint and fetches
    the recent episode release feed from /content/v2/discover/browse.
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://www.crunchyroll.com",
        "Referer": "https://www.crunchyroll.com/releasecalendar",
    })

    try:
        tok_res = session.post(
            CR_TOKEN_URL,
            headers={
                "Authorization": CR_BASIC_AUTH,
                "Content-Type": "application/x-www-form-urlencoded",
                "ETP-Anonymous-ID": str(uuid.uuid4()),
            },
            data={"grant_type": "client_id"},
            timeout=15,
        )
        if tok_res.status_code != 200:
            print(f"❌ Crunchyroll auth failed ({tok_res.status_code}): {tok_res.text[:200]}")
            return None

        token = tok_res.json().get("access_token")
        if not token:
            print("❌ Crunchyroll auth response missing access_token.")
            return None

        tomorrow_midnight = (now_local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        window_start = tomorrow_midnight - timedelta(days=3)

        all_items = []
        start_offset = 0

        while start_offset < 500:
            params = {
                "type": "episode",
                "sort_by": "newly_added",
                "ratings": "true",
                "n": 100,
                "start": start_offset,
                "from_date": int(window_start.timestamp() * 1000),
                "to_date": int(tomorrow_midnight.timestamp() * 1000),
                "locale": "en-US",
            }
            browse_res = session.get(
                CR_BROWSE_URL,
                headers={"Authorization": f"Bearer {token}"},
                params=params,
                timeout=20,
            )
            if browse_res.status_code != 200:
                print(f"❌ Crunchyroll browse API failed ({browse_res.status_code}): {browse_res.text[:200]}")
                return None

            payload = browse_res.json()
            batch = payload.get("data", [])
            all_items.extend(batch)

            total_available = payload.get("total", len(all_items))
            if not batch or len(all_items) >= total_available:
                break
            start_offset += len(batch)

        return all_items
    except Exception as e:
        print(f"❌ Error querying Crunchyroll API: {e}")
        return None


def get_release_date_local(meta: dict, tz: ZoneInfo):
    """Resolves the episode's US Eastern release date from Crunchyroll metadata."""
    for field in ("premium_available_date", "available_date"):
        raw_ts = meta.get(field)
        if raw_ts and not str(raw_ts).startswith("9998"):
            try:
                dt_utc = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                return dt_utc.astimezone(tz).date()
            except ValueError:
                pass

    for field in ("episode_air_date", "upload_date"):
        raw_ts = meta.get(field)
        if raw_ts and not str(raw_ts).startswith("9998"):
            try:
                dt_utc = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                # Date-only timestamps arrive as midnight UTC (T00:00:00.000Z); keep their calendar date
                if dt_utc.hour == 0 and dt_utc.minute == 0 and dt_utc.second == 0:
                    return dt_utc.date()
                return dt_utc.astimezone(tz).date()
            except ValueError:
                pass

    return None


def format_episode_info(meta: dict) -> tuple[str, int | None]:
    """Extracts a clean episode label and integer episode number for DB updates."""
    ep_num = meta.get("episode_number")
    if isinstance(ep_num, int):
        return f"Episode {ep_num}", ep_num
    if isinstance(ep_num, float):
        clean_num = int(ep_num) if ep_num.is_integer() else ep_num
        return f"Episode {clean_num}", int(ep_num)

    ep_str = str(meta.get("episode") or "").strip()
    if ep_str:
        nums = [int(n) for n in re.findall(r'\d+', ep_str)]
        if "-" in ep_str and nums:
            return f"Episodes {ep_str}", max(nums)
        if nums:
            return f"Episode {ep_str}", max(nums)

    return "New Drop", None


def match_watchlist_title(series_title: str, scan_watchlist: list[str]) -> str | None:
    """Matches a Crunchyroll series_title against the user's watchlist (exact first, then substring)."""
    s_clean = series_title.strip().lower()
    if not s_clean:
        return None

    for anime in scan_watchlist:
        if anime.strip().lower() == s_clean:
            return anime

    for anime in scan_watchlist:
        a_clean = anime.strip().lower()
        if a_clean in s_clean or (len(s_clean) >= 4 and s_clean in a_clean):
            return anime

    return None


# ─── MAIN SCANNER ENGINE ──────────────────────────────────────────────────────
def scan_live_calendar():
    init_db()

    scan_watchlist = get_scan_targets()
    active_watching = get_active_watching_list()

    if not scan_watchlist:
        print("ℹ️ No 'Watching' or 'Dormant' shows in database. Skipping scan.")
        return

    tz_local = ZoneInfo("America/New_York")
    now_local = datetime.now(tz_local)
    today_date = now_local.date()
    today_weekday = now_local.weekday()

    print(f"🛰️ Fetching Crunchyroll release feed for {now_local.strftime('%A %Y-%m-%d')}...")
    episodes = fetch_recent_crunchyroll_episodes(now_local)
    if episodes is None:
        print("⚠️ Aborting scan due to Crunchyroll API fetch failure (skipping false alerts).")
        return

    print(f"📦 Retrieved {len(episodes)} recent episode entries. Filtering for en-US dubs airing today...\n")

    matched_drops = []
    found_titles_today = set()

    for item in episodes:
        meta = item.get("episode_metadata") or {}

        if meta.get("is_clip"):
            continue

        if str(meta.get("audio_locale", "")).lower() != "en-us":
            continue

        release_date = get_release_date_local(meta, tz_local)
        if release_date != today_date:
            continue

        series_title = meta.get("series_title") or item.get("title") or ""
        matched_watchlist_name = match_watchlist_title(series_title, scan_watchlist)
        if not matched_watchlist_name:
            continue

        episode_string, explicit_ep_num = format_episode_info(meta)

        process_episode_drop(matched_watchlist_name, today_weekday, episode_string, explicit_ep_num)

        if matched_watchlist_name in active_watching:
            found_titles_today.add(matched_watchlist_name)

        clean_entry = (series_title, episode_string)
        if clean_entry not in matched_drops:
            print(f"   🎯 MATCH: {series_title} ({episode_string})")
            matched_drops.append(clean_entry)

    print("\n" + "=" * 50 + "\n")

    # 1. Process schedule anomalies for the day
    missing_alerts = check_missing_schedules(found_titles_today, today_weekday)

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