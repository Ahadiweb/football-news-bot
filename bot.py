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

RSS_FEEDS = {
    "BBC Sport": "https://feeds.bbci.co.uk/sport/football/rss.xml",
    "Sky Sports": "https://www.skysports.com/rss/11095",
    "The Guardian": "https://www.theguardian.com/football/rss",
}

HISTORY_FILE = "history.txt"
LAST_POST_FILE = "last_post.txt"
MIN_GAP = timedelta(hours=3, minutes=30)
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


def posted_recently():
    if not os.path.exists(LAST_POST_FILE):
        return False
    with open(LAST_POST_FILE, "r", encoding="utf-8") as f:
        last = datetime.fromisoformat(f.read().strip())
    return datetime.now(timezone.utc) - last < MIN_GAP


def save_post_time():
    with open(LAST_POST_FILE, "w", encoding="utf-8") as f:
        f.write(datetime.now(timezone.utc).isoformat())


def get_articles(history):
    posted = "\n".join(history)
    articles = []
    for source, url in RSS_FEEDS.items():
        try:
            response = requests.get(url, headers=HEADERS, timeout=20)
            response.raise_for_status()
        except requests.RequestException as error:
            print(f"{source} failed: {error}")
            continue
        for entry in feedparser.parse(response.content).entries[:8]:
            if entry.link not in posted:
                articles.append({"source": source, "entry": entry})
    return articles


def write_post(articles, history):
    news = "\n".join(
        f"{i}. {a['entry'].title} - {a['entry'].get('summary', '')[:300]}"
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

Return JSON with these keys:
"index": number of the chosen story
"headline": short Amharic headline without emojis
"sentences": list of 2-3 short Amharic sentences without emojis, under 500 characters in total
"hashtags": 2-3 hashtags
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
        {"headline": post["headline"], "sentences": post["sentences"]},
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

Return JSON with the same keys: "headline" and "sentences".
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


def send_telegram(method, payload):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    payload["chat_id"] = os.environ["TELEGRAM_CHANNEL_ID"]
    payload["parse_mode"] = "HTML"
    return requests.post(
        f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=30
    )


def main():
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and posted_recently():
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

    summary = " ".join(entry.get("summary", "")[:200].split())
    save_post_time()
    save_history(f"{entry.link} | {entry.title} | {summary}")
    print("Posted successfully.")


if __name__ == "__main__":
    main()
