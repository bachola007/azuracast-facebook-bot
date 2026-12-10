"""Mawalking Radio Facebook bot.

Checks AzuraCast every minute and posts to the Facebook Page:

* LIVE DJ: as soon as a streamer goes live, post once per live session
  with the DJ's name and their artwork.
* PLAYLIST (AutoDJ): every POST_INTERVAL seconds, post the current song,
  its album art and the playlist it came from. Listener requests are
  labeled as such.
"""
import json
import os
import time

import requests

AZURACAST_API = os.getenv(
    "AZURACAST_API",
    "https://www.mawalkingradio.app/api/nowplaying/mawalking_radio")
FB_PAGE_ID = os.getenv("FB_PAGE_ID", "")
FB_ACCESS_TOKEN = os.getenv("FB_ACCESS_TOKEN", "")
GRAPH_VERSION = os.getenv("GRAPH_API_VERSION", "v25.0")
STREAM_URL = os.getenv("STREAM_URL", "https://bit.ly/42rrCnl")
HASHTAGS = os.getenv("HASHTAGS", "#Rhumba")
# Optional image for live posts (e.g. a "LIVE" graphic or station logo).
LIVE_IMAGE_URL = os.getenv("LIVE_IMAGE_URL", "")

POST_INTERVAL = int(os.getenv("POST_INTERVAL", "7200"))   # playlist posts
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))   # live detection
STATE_FILE = os.getenv("STATE_FILE", "/tmp/fb_bot_state.json")

# Titles AzuraCast or DJ software send when there is no real track info.
PLACEHOLDER_TITLES = {"", "live broadcast", "live", "unknown", "stream"}


# ----------------------------------------
# UTIL: SEND ERROR ALERT (email or WhatsApp)
# ----------------------------------------
def send_alert(message):
    """Hook for Twilio/SendGrid alerts. Prints for now."""
    print("⚠️ ALERT:", message)


# ----------------------------------------
# TRACK PARSING
# ----------------------------------------
def parse_song_info(song):
    raw_title = song.get("title", "") or ""
    raw_artist = song.get("artist", "") or ""
    raw_text = song.get("text", "") or ""

    # Fallback to "text" if title/artist is empty
    if not raw_title or not raw_artist:
        parts = raw_text.split(" - ")
        if len(parts) >= 2:
            raw_artist = raw_artist or parts[0].strip()
            raw_title = raw_title or " - ".join(parts[1:]).strip()

    if not raw_title:
        raw_title = raw_text
    if not raw_artist:
        raw_artist = "Mawalking Radio Mix"

    return raw_title.strip(), raw_artist.strip()


def has_real_track(title):
    return title.strip().lower() not in PLACEHOLDER_TITLES


# ----------------------------------------
# FETCH NOW PLAYING
# ----------------------------------------
def parse_now_playing(data):
    """Turn AzuraCast's now-playing JSON into the fields the bot needs."""
    now = data.get("now_playing") or {}
    song = now.get("song") or {}
    live = data.get("live") or {}
    title, artist = parse_song_info(song)
    song_art = song.get("art") or now.get("art")

    if live.get("is_live"):
        mode = "live"
    elif now.get("is_request"):
        mode = "request"
    else:
        mode = "playlist"

    return {
        "mode": mode,
        "title": title,
        "artist": artist,
        "song_art": song_art,
        "playlist": (now.get("playlist") or "").strip(),
        "streamer": ((live.get("streamer_name") or now.get("streamer")
                      or "").strip() or "a special guest DJ"),
        "live_art": live.get("art"),
        "broadcast_start": live.get("broadcast_start"),
        "dj_track": is_dj_track(now, song, live),
    }


def is_dj_track(now, song, live):
    """True only when the current track info came from the live DJ.

    When a DJ connects, AzuraCast keeps reporting the last AutoDJ song for
    a moment. That stale song still has a playlist name, or started before
    the live broadcast began, so it is ignored.
    """
    if not live.get("is_live"):
        return False
    if (now.get("playlist") or "").strip():
        return False
    started = live.get("broadcast_start")
    played_at = now.get("played_at")
    if started and played_at and played_at < started:
        return False
    title = (song.get("title") or song.get("text") or "").strip()
    return has_real_track(title)


def get_now_playing():
    try:
        r = requests.get(AZURACAST_API, timeout=12)
        r.raise_for_status()
        payload = r.json()
        data = payload[0] if isinstance(payload, list) else payload
        return parse_now_playing(data)
    except Exception as e:
        send_alert(f"API ERROR: {e}")
        return None


# ----------------------------------------
# CAPTIONS
# ----------------------------------------
def build_live_post(np):
    """Caption and image for a live DJ session."""
    lines = [f"🔴 LIVE NOW on Mawalking Radio: {np['streamer']} "
             f"is on the decks!"]
    if np["dj_track"]:
        # Only track info the DJ's software sent, never the old playlist.
        if np["artist"] and np["artist"] != "Mawalking Radio Mix":
            lines.append(f'🎵 Playing: "{np["title"]}" by {np["artist"]}')
        else:
            lines.append(f'🎵 Playing: "{np["title"]}"')
    lines.append(f"\n🎧 Tune in live: {STREAM_URL}\n@followers {HASHTAGS}")
    # DJ artwork, else the optional LIVE_IMAGE_URL; never the playlist's
    # album art. With no image, post_to_facebook makes a text + link post.
    image = np["live_art"] or LIVE_IMAGE_URL or None
    return "\n".join(lines), image


def build_playlist_post(np):
    """Caption and image for an AutoDJ/playlist or listener-request song."""
    lines = [f'🎵 Now playing: "{np["title"]}" by {np["artist"]}']
    if np["mode"] == "request":
        lines.append("🙋 Listener request!")
    elif np["playlist"]:
        lines.append(f"📀 Playlist: {np['playlist']}")
    lines.append(f"\n🎧 @followers {HASHTAGS} Listen live: {STREAM_URL}")
    return "\n".join(lines), np["song_art"]


# ----------------------------------------
# STATE (survives loop iterations; /tmp resets on dyno restart)
# ----------------------------------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except OSError as e:
        send_alert(f"Could not save state: {e}")


# ----------------------------------------
# FACEBOOK POST WITH RETRY
# ----------------------------------------
def post_to_facebook(caption, image_url, retries=3):
    """Photo post when there's an image, otherwise a text post with link."""
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}"
    if image_url:
        url = f"{base}/photos"
        payload = {"caption": caption, "url": image_url}
    else:
        url = f"{base}/feed"
        payload = {"message": caption, "link": STREAM_URL}
    payload["access_token"] = FB_ACCESS_TOKEN

    for attempt in range(1, retries + 1):
        try:
            response = requests.post(url, data=payload, timeout=20)
            print(f"FB Response {attempt}: {response.status_code} "
                  f"{response.text}")
            if response.status_code == 200:
                return True
            if response.status_code in (400, 401, 403):
                # Bad token or bad request: retrying won't help.
                send_alert(f"Facebook Error: {response.text}")
                return False
            if response.status_code == 429:
                send_alert(f"Facebook rate limit: {response.text}")
        except requests.RequestException as e:
            send_alert(f"Facebook POST EXCEPTION: {e}")
        time.sleep(attempt * 3)
    return False


# ----------------------------------------
# ONE CHECK
# ----------------------------------------
def run_once(state, now=None):
    """Decide whether to post right now. Returns what was posted, if any."""
    now = time.time() if now is None else now
    np = get_now_playing()
    if not np or not np["title"]:
        print("⚠ No song detected, retrying later.")
        return None

    if np["mode"] == "live":
        # One post per live session. broadcast_start identifies the
        # session; fall back to the DJ name if AzuraCast doesn't send it.
        session_id = f"{np['streamer']}|{np['broadcast_start'] or ''}"
        if state.get("live_session") == session_id:
            return None
        caption, image = build_live_post(np)
        if post_to_facebook(caption, image):
            print(f"✅ Posted LIVE: {np['streamer']}")
            state["live_session"] = session_id
            state["last_post_time"] = now
            save_state(state)
            return "live"
        print("❌ Failed to post live announcement.")
        return None

    # Back on the playlist: forget the finished live session.
    state.pop("live_session", None)

    if now - state.get("last_post_time", 0) < POST_INTERVAL:
        return None
    track_id = f"{np['artist']}|{np['title']}"
    if track_id == state.get("last_track"):
        print(f"⏳ Already posted this track: {track_id}")
        return None

    caption, image = build_playlist_post(np)
    if post_to_facebook(caption, image):
        print(f"✅ Posted {np['mode']}: {track_id}")
        state["last_track"] = track_id
        state["last_post_time"] = now
        save_state(state)
        return np["mode"]
    print("❌ Failed to post to Facebook.")
    return None


# ----------------------------------------
# MAIN LOOP
# ----------------------------------------
def main():
    print("🚀 Mawalking Radio Facebook Bot Started")
    state = load_state()
    while True:
        run_once(state)
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
