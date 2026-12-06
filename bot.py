import html
import json
import os
from datetime import datetime, timedelta, timezone

import feedparser
import requests
from google import genai

MODEL = "gemini-3.5-flash-lite"
EDITOR_MODEL = "gemini-3.8-flash"
EMOJIS = ["📰", "🔥", "📌"]

RSS_FEEDS = [
    {"name": "BBC Sport",
     "url": "https://feeds.bbci.co.uk/sport/football/rss.xml"},
    {"name": "Sky Sports",
     "url": "https://www.skysports.com/rss/11095"},
    {"name": "The Guardian",
     "url": "https://www.theguardian.com/football/rss"},
]

HISTORY_FILE = "history.txt"
STATE_FILE = "state.json"
LEGACY_FILE = "last_post.txt"
MIN_POST_GAP = timedelta(hours=3, minutes=30)
MIN_POLL_GAP = timedelta(hours=7)
SIGNATURE = "AHADI Agent | የእግር ኳስ ወኪል"
HEADERS = {"User-Agent": "Mozilla/5.0"}


def read_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        return [line for line in f.read().splitlines() if line.strip()]


def save_history(line):
    lines = read_history() + [line]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines[-60:]) + "\n")


def read_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    state = {"posts": 0}
    if os.path.exists(LEGACY_FILE):
        with open(LEGACY_FILE, "r", encoding="utf-8") as f:
            state["last_post"] = f.read().strip()
    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)


def hours_since(state, key):
    value = state.get(key)
    if not value:
        return None
    return datetime.now(timezone.utc) - datetime.fromisoformat(value)


def get_articles(history):
    posted = "\n".join(history)
    articles = []
    for feed in RSS_FEEDS:
        try:
            response = requests.get(feed["url"], headers=HEADERS, timeout=20)
            response.raise_for_status()
        except requests.RequestException as error:
            print(f"{feed['name']} failed: {error}")
            continue
        found = 0
        for entry in feedparser.parse(response.content).entries[:10]:
            if entry.link in posted:
                continue
            articles.append({"source": feed["name"], "entry": entry})
            found += 1
        print(f"{feed['name']}: {found} new stories")
    return articles


def write_post(articles, history):
    news = "\n".join(
        f"{i}. [{a['source']}] {a['entry'].title} - {a['entry'].get('summary', '')[:300]}"
        for i, a in enumerate(articles)
    )
    recent = "\n".join(history)
    prompt = f"""
You are an Ethiopian football news editor for a Telegram channel.

News list:
{news}

Already posted (do not repeat these stories):
{recent}

Pick the single biggest story that has not been posted.
A story is already posted if it covers the same event, quote or announcement,
even when it comes from a different source or has a different title.
If every story is already posted, return {{"index": -1}}.
Write it in natural, correct Amharic. Use only facts from the list, never invent anything.
Write player and club names in Amharic letters.
Write the summary in your own words, do not translate the source sentence by sentence.
Check every word's spelling and meaning before answering.
For dissent towards a referee, write "ዳኛን በመቃወም". Never write "በዕቃ ተቃውሞ".

Also create a Telegram poll for fans, only if the story is an upcoming match,
a match result, a transfer or a manager debate. Otherwise use null.
For an upcoming match, make it a prediction with 3 options: home win, draw, away win, using the team names.
For other stories, ask one short opinion question with 2-4 short options.
Do not invent facts in the poll. Question under 250 characters, each option under 80 characters, no emojis.

Return JSON with these keys:
"index": number of the chosen story
"headline": short Amharic headline without emojis
"sentences": list of 2-3 short Amharic sentences without emojis, under 500 characters in total
"hashtags": 2-3 hashtags
"poll": null or {{"question": "...", "options": ["...", "..."]}}
"""
    return ask_gemini(MODEL, prompt)


def ask_gemini(model, prompt):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    return json.loads(response.text)


def proofread(post, entry):
    draft = json.dumps(
        {
            "headline": post["headline"],
            "sentences": post["sentences"],
            "poll": post.get("poll"),
        },
        ensure_ascii=False,
    )
    prompt = f"""
You are a strict Amharic proofreader.

Original news:
{entry.title} - {entry.get('summary', '')[:300]}

Amharic draft:
{draft}

Fix spelling, grammar, wrong words, verb agreement and unnatural phrasing.
A contract is "ውል". Use simple everyday Amharic.
Remove repeated information. Keep only facts found in the original news.
Do not add emojis or any stray characters.
Keep the poll if there is one, and proofread its question and options too.

Return JSON with the same keys: "headline", "sentences" and "poll".
"""
    for model in (EDITOR_MODEL, MODEL):
        try:
            checked = ask_gemini(model, prompt)
            if checked["headline"] and checked["sentences"]:
                print(f"Proofread by {model}")
                post.update(checked)
                return post
        except Exception as error:
            print(f"Proofreading with {model} failed: {error}")
    return post


def clean_poll(poll):
    if not isinstance(poll, dict):
        return None
    question = str(poll.get("question", "")).strip()[:300]
    options = poll.get("options")
    if not question or not isinstance(options, list):
        return None
    options = [str(o).strip()[:100] for o in options if str(o).strip()][:10]
    if len(options) < 2:
        return None
    return {"question": question, "options": options}


def send_telegram(method, payload):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    payload["chat_id"] = os.environ["TELEGRAM_CHANNEL_ID"]
    if method == "sendMessage":
        payload["parse_mode"] = "HTML"
    return requests.post(
        f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=30
    )


def main():
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    state = read_state()

    since_post = hours_since(state, "last_post")
    if scheduled and since_post is not None and since_post < MIN_POST_GAP:
        print("Posted recently, skipping.")
        return

    history = read_history()
    articles = get_articles(history)

    if not articles:
        print("No new stories.")
        return

    post = write_post(articles, history)
    index = int(post["index"])
    if not 0 <= index < len(articles):
        print("No new stories.")
        return
    article = articles[index]
    entry = article["entry"]
    post = proofread(post, entry)
    body = "\n".join(
        f"{emoji} {sentence}" for emoji, sentence in zip(EMOJIS, post["sentences"])
    )

    hashtags = post["hashtags"]
    if isinstance(hashtags, list):
        hashtags = " ".join(hashtags)

    text = (
        f"<b>⚽ {html.escape(post['headline'])}</b>\n\n"
        f"{html.escape(body)}\n\n"
        f"🔗 <a href=\"{html.escape(entry.link)}\">ሙሉውን ያንብቡ - {article['source']}</a>\n\n"
        f"{html.escape(hashtags)}\n\n"
        f"✍️ {SIGNATURE}"
    )

    result = send_telegram("sendMessage", {
        "text": text,
        "link_preview_options": {
            "url": entry.link,
            "prefer_large_media": True,
            "show_above_text": True,
        },
    })
    if not result.ok:
        raise RuntimeError(f"Telegram error: {result.text}")

    now = datetime.now(timezone.utc).isoformat()
    summary = " ".join(entry.get("summary", "")[:200].split())
    state["last_post"] = now
    state["posts"] = state.get("posts", 0) + 1
    save_history(f"{entry.link} | {entry.title} | {summary}")

    poll = clean_poll(post.get("poll"))
    since_poll = hours_since(state, "last_poll")
    if poll and (not scheduled or since_poll is None or since_poll >= MIN_POLL_GAP):
        poll_result = send_telegram("sendPoll", {
            "question": poll["question"],
            "options": poll["options"],
            "is_anonymous": True,
        })
        if poll_result.ok:
            state["last_poll"] = now
            print("Poll sent.")
        else:
            print(f"Poll failed: {poll_result.text}")

    save_state(state)
    print("Posted successfully.")


if __name__ == "__main__":
    main()
