import os
import time
import json
import logging
import requests
from datetime import datetime, timezone
from flask import Flask
import threading

# ========== Configuration ==========

YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY", "YOUR_YOUTUBE_API_KEY")
CHANNEL_ID = os.getenv("CHANNEL_ID", "YOUR_CHANNEL_ID")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "YOUR_DISCORD_WEBHOOK_URL")


POLL_INTERVAL = 900  # 15 minutes in seconds
STATE_FILE = "upload_state.json"
MAX_BACKOFF = 3600

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
app = Flask(__name__)


# ========== Persistent State ==========

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            logging.warning("Could not load state file: %s", e)
    return {}

def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
    except Exception as e:
        logging.warning("Failed to save state file: %s", e)


# ========== YouTube / Fetching logic ==========

def fetch_latest_upload_videos(channel_id, api_key, max_results):
    """
    Fetch latest videos from the channel (using search API) — includes live / uploaded.
    Return list of dicts: {'videoId', 'publishedAt', 'title'}
    """
    url = "https://www.googleapis.com/youtube/v3/search"
    params = {
        "part": "snippet",
        "channelId": channel_id,
        "order": "date",
        "type": "video",
        "maxResults": max_results,
        "key": api_key
    }
    resp = requests.get(url, params=params, timeout=10)
    if resp.status_code != 200:
        logging.error("YouTube API (search) error %d: %s", resp.status_code, resp.text)
        return []
    data = resp.json()
    items = data.get("items", [])
    videos = []
    for it in items:
        sn = it.get("snippet", {})
        vid = it["id"]["videoId"]
        videos.append({
            "videoId": vid,
            "publishedAt": sn.get("publishedAt"),
            "title": sn.get("title", "")
        })
    return videos


def filter_out_past_livestreams(video_list, api_key):
    """
    Given list of video dicts, filter out those that were live streams (past or ongoing).
    We call videos endpoint with part=liveStreamingDetails to detect live / past livestreams.
    """
    filtered = []
    BATCH = 50
    for i in range(0, len(video_list), BATCH):
        batch = video_list[i : i + BATCH]
        ids = [v["videoId"] for v in batch]
        url = "https://www.googleapis.com/youtube/v3/videos"
        params = {
            "part": "liveStreamingDetails",
            "id": ",".join(ids),
            "key": api_key
        }
        resp = requests.get(url, params=params, timeout=10)
        if resp.status_code != 200:
            logging.error("YouTube API (videos) error %d: %s", resp.status_code, resp.text)
            # In case of error, to be safe, include those we can't check?
            # But here, skip filtering; better to skip all in error case.
            continue
        data = resp.json()
        items = data.get("items", [])
        # map videoId -> liveStreamingDetails
        ls_map = {item["id"]: item.get("liveStreamingDetails") for item in items}
        for v in batch:
            ls = ls_map.get(v["videoId"])
            # If no liveStreamingDetails => not a live posted video
            if ls is None:
                filtered.append(v)
            else:
                # If liveStreamingDetails present:
                # - If it has actualEndTime, it's a past live -> skip
                # - If it has actualStartTime but no actualEndTime -> probably still live -> skip
                # - If it's upcoming (liveBroadcastContent) it'll also appear in this
                if "actualEndTime" in ls:
                    # skip it (past live)
                    pass
                else:
                    # skip ongoing / upcoming
                    pass
    return filtered


# ========== Discord ==========

def notify_discord_new_video(video):
    video_id = video["videoId"]
    title = video.get("title", "")
    published = video.get("publishedAt")
    url = f"https://youtu.be/{video_id}"

    content = "@everyone Check out new video!"
    embed = {
       "title": "📢 GoatyaGG uploaded new video!",
        "description": title,
        "url": url
    }
    payload = {
        "content": content,
        "embeds": [embed],
        "allowed_mentions": {"parse": ["everyone"] # this lets @everyone actually ping
            }    
    }
    headers = {"Content-Type": "application/json"}
    resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, headers=headers)
    if resp.status_code not in (200, 204):
        logging.warning("Discord webhook failed: %d %s", resp.status_code, resp.text)


# ========== Poll Loop ==========

def run_poll_loop():
    state = load_state()
    last_notified = state.get("last_notified_video_id", None)
    backoff = POLL_INTERVAL
    logging.info("Starting poll loop")

    while True:
        try:
            vids = fetch_latest_upload_videos(CHANNEL_ID, YOUTUBE_API_KEY, max_results=10)
            if vids:
                non_live = filter_out_past_livestreams(vids, YOUTUBE_API_KEY)
                if non_live:
                    # non_live sorted in order returned (by date desc)
                    newest = non_live[0]
                    vid = newest["videoId"]
                    if last_notified is None or vid != last_notified:
                        logging.info("Found new non-live video %s — sending notification", vid)
                        notify_discord_new_video(newest)
                        last_notified = vid
                        state["last_notified_video_id"] = vid
                        save_state(state)
                    else:
                        logging.debug("Already notified for %s", vid)
                else:
                    logging.debug("No non-live videos in fetched set")
            else:
                logging.debug("No videos fetched")

            backoff = POLL_INTERVAL
        except Exception as e:
            logging.error("Exception in polling: %s", e)
            backoff = min(backoff * 2, MAX_BACKOFF)

        logging.info("Sleeping for %d seconds", backoff)
        time.sleep(backoff)


# ========== Flask / Heartbeat ==========

def heartbeat_loop():
    url = os.getenv("APP_URL")
    while True:
        if url:
            try:
                requests.get(url, timeout=5)
            except Exception as e:
                logging.warning("Heartbeat ping failed: %s", e)
        time.sleep(5 * 60)

@app.route("/")
def home():
    return "✅ YouTube → Discord notifier running"

if __name__ == "__main__":
    if not (YOUTUBE_API_KEY and CHANNEL_ID and DISCORD_WEBHOOK_URL):
        logging.error("Missing config")
        exit(1)

    threading.Thread(target=run_poll_loop, daemon=True).start()
    threading.Thread(target=heartbeat_loop, daemon=True).start()

    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
