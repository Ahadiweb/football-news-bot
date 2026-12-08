import calendar
import html
import json
import os
import time
from datetime import datetime, timedelta, timezone

import feedparser
import requests
from google import genai
from google.genai import types

MODEL = "gemini-3.5-flash-lite"
EDITOR_MODEL = "gemini-3.8-flash"
EMOJIS = ["📰", "🔥", "📌"]

RSS_FEEDS = [
    {"name": "BBC Sport", "url": "https://feeds.bbci.co.uk/sport/football/rss.xml"},
    {"name": "Sky Sports", "url": "https://www.skysports.com/rss/11095"},
    {"name": "CBS Sports", "url": "https://www.cbssports.com/rss/headlines/soccer/"},
    {"name": "The Independent", "url": "https://www.independent.co.uk/sport/football/rss"},
    {"name": "The Telegraph", "url": "https://www.telegraph.co.uk/football/rss.xml"},
]

GLOSSARY = """
Manchester United = ማንችስተር ዩናይትድ
Manchester City = ማንችስተር ሲቲ
Liverpool = ሊቨርፑል
Arsenal = አርሰናል
Chelsea = ቼልሲ
Tottenham = ቶተንሃም
Newcastle United = ኒውካስል ዩናይትድ
Real Madrid = ሪያል ማድሪድ
Barcelona = ባርሴሎና
Bayern Munich = ባየርን ሙኒክ
Premier League = ፕሪሚየር ሊግ
Champions League = ቻምፒዮንስ ሊግ
contract = ውል
referee = ዳኛ
"""

SKIP_WORDS = [
    "quiz", "tickets", "ticket prices", "how to watch", "what time", "tv channel",
    "live blog", "as it happened", "live updates", "podcast", "newsletter",
    "fantasy", "betting", "odds", "competition:", "win a ",
]

RETRY_WAITS = [8, 20, 40]
BUSY_WORDS = ["503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "timed out", "Timeout", "DEADLINE"]
MAX_CYCLES = 4
DAILY_BUDGET = 500
PER_FEED = 8
HISTORY_LINES = 150
MIN_POST_GAP = timedelta(minutes=25)
MIN_POLL_GAP = timedelta(hours=4)
MAX_AGE = timedelta(hours=5)

HISTORY_FILE = "history.txt"
STATE_FILE = "state.json"
LEGACY_FILE = "last_post.txt"
SIGNATURE = "AHADI Agent | የእግር ኳስ ወኪል"
HEADERS = {"User-Agent": "Mozilla/5.0"}


class QuotaError(Exception):
    pass


class TemporaryError(Exception):
    pass


def read_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, "r", encoding="utf-8") as f:
        return [line for line in f.read().splitlines() if line.strip()]


def save_history(line):
    lines = read_history() + [line]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines[-HISTORY_LINES:]) + "\n")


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


def time_since(state, key):
    value = state.get(key)
    if not value:
        return None
    return datetime.now(timezone.utc) - datetime.fromisoformat(value)


def quota_day():
    return (datetime.now(timezone.utc) - timedelta(hours=8)).strftime("%Y-%m-%d")


def ask_gemini(state, model, prompt):
    usage = state.get("usage", {})
    if usage.get("day") != quota_day():
        usage = {"day": quota_day(), "count": 0, "blocked": []}
    state["usage"] = usage
    if model in usage["blocked"] or usage["count"] >= DAILY_BUDGET:
        raise QuotaError(model)
    client = genai.Client(
        api_key=os.environ["GEMINI_API_KEY"],
        http_options=types.HttpOptions(
            timeout=60000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    for attempt in range(len(RETRY_WAITS) + 1):
        usage["count"] += 1
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            return json.loads(response.text)
        except Exception as error:
            message = str(error)
            if "PerDay" in message:
                usage["blocked"].append(model)
                raise QuotaError(model)
            busy = any(w in message for w in BUSY_WORDS)
            if not busy:
                print(f"{model} failed: {message[:150]}")
                raise TemporaryError(model)
            if attempt < len(RETRY_WAITS):
                wait = RETRY_WAITS[attempt]
                print(f"{model} is busy, retrying in {wait} seconds.")
                time.sleep(wait)
    print(f"{model} is still busy, giving up for now.")
    raise TemporaryError(model)


def get_articles(history):
    posted = "\n".join(history)
    articles = []
    now = datetime.now(timezone.utc)
    for feed in RSS_FEEDS:
        try:
            response = requests.get(feed["url"], headers=HEADERS, timeout=20)
            response.raise_for_status()
        except requests.RequestException as error:
            print(f"{feed['name']} failed: {error}")
            continue
        entries = sorted(
            feedparser.parse(response.content).entries,
            key=lambda e: e.get("published_parsed") or (0,),
            reverse=True,
        )
        found = 0
        for entry in entries[:15]:
            if found >= PER_FEED:
                break
            if entry.get("published_parsed"):
                published = datetime.fromtimestamp(
                    calendar.timegm(entry.published_parsed), timezone.utc
                )
                if now - published > MAX_AGE:
                    continue
            if entry.link in posted:
                continue
            title = entry.title.lower()
            if any(word in title for word in SKIP_WORDS):
                continue
            articles.append({"source": feed["name"], "entry": entry})
            found += 1
        print(f"{feed['name']}: {len(entries)} read, {found} new")
    return articles


def write_post(state, articles, history):
    news = "\n".join(
        f"{i}. [{a['source']}] {a['entry'].title} - {a['entry'].get('summary', '')[:250]}"
        for i, a in enumerate(articles)
    )
    recent = "\n".join(history)
    prompt = f"""
You are an Ethiopian football news editor for a Telegram channel.

News list:
{news}

Already posted or rejected (do not repeat these stories):
{recent}

Pick the single most important story that has not been posted.
A story is already posted if it covers the same event, quote or announcement,
even when it comes from a different source or has a different title.
Prefer stories with real news: results, injuries, team news, transfers, manager quotes, big match previews and league updates.
Routine press conferences and opinion pieces are fine only if they contain real news.
If there is no new story with real news, return {{"index": -1}}.
Write it in natural, correct Amharic. Use only facts from the list, never invent anything.
Use these Amharic names exactly:
{GLOSSARY}
Write other player and club names in Amharic letters, spelled the same way every time.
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
    for model in (MODEL, EDITOR_MODEL):
        try:
            return ask_gemini(state, model, prompt)
        except (QuotaError, TemporaryError):
            continue
    raise TemporaryError("write")


def local_problems(post):
    problems = []
    for text in [post.get("headline", "")] + list(post.get("sentences", [])):
        letters = [c for c in str(text) if c.isalpha()]
        if not letters:
            problems.append("An empty line.")
            continue
        ethiopic = [c for c in letters if "ሀ" <= c <= "፿"]
        if len(ethiopic) / len(letters) < 0.8:
            problems.append(f"This text is not mainly Amharic: {text}")
    if sum(len(str(s)) for s in post.get("sentences", [])) > 600:
        problems.append("The sentences are too long.")
    return problems


def review(state, post, entry):
    for cycle in range(1, MAX_CYCLES + 1):
        draft = json.dumps(
            {
                "headline": post["headline"],
                "sentences": post["sentences"],
                "poll": post.get("poll"),
            },
            ensure_ascii=False,
        )
        found = local_problems(post)
        prompt = f"""
You are a strict Amharic news editor and fact-checker.

Original news:
{entry.title} - {entry.get('summary', '')[:400]}

Amharic draft:
{draft}

Problems found by code: {found if found else "none"}

Only fix real errors: a wrong or missing fact, a wrong name, or a clear Amharic mistake.
Do not rephrase text that is already correct and natural. Do not change style or word choice for taste.
If the draft has no real error, return it unchanged with "ok": true.

Check and fix every point:
1. Facts: every name, number, score, date and club must match the original. Remove anything that is not in the original.
2. Names: use these Amharic names exactly:
{GLOSSARY}
Spell other names the same way everywhere in the draft.
3. Amharic: fix spelling, grammar, wrong words, verb agreement and unnatural phrasing. Use simple everyday Amharic.
4. Remove repeated information. No emojis or stray characters.
5. Poll: proofread it and make sure it does not state anything false.

Return JSON with these keys:
"ok": true only if the draft needed no change, otherwise false
"problems": list of short English notes about what you changed
"headline", "sentences", "poll": the corrected version
"""
        result = None
        for model in (EDITOR_MODEL, MODEL):
            try:
                result = ask_gemini(state, model, prompt)
                break
            except (QuotaError, TemporaryError):
                continue
        if result is None:
            raise TemporaryError("review")
        unchanged = False
        if result.get("headline") and result.get("sentences"):
            unchanged = (
                result["headline"] == post["headline"]
                and result["sentences"] == post["sentences"]
            )
            post["headline"] = result["headline"]
            post["sentences"] = result["sentences"]
            post["poll"] = result.get("poll")
        if (result.get("ok") is True or unchanged) and not local_problems(post):
            print(f"Approved in cycle {cycle}.")
            return post
        print(f"Cycle {cycle} problems: {result.get('problems')}")
    return None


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


def run(state):
    scheduled = os.environ.get("FORCE") != "true"

    since_post = time_since(state, "last_post")
    if scheduled and since_post is not None and since_post < MIN_POST_GAP:
        print("Posted recently, skipping.")
        return

    history = read_history()
    articles = get_articles(history)
    if not articles:
        print("No new stories.")
        return

    try:
        post = write_post(state, articles, history)
        index = int(post["index"])
        if not 0 <= index < len(articles):
            print("No important new story.")
            return
        article = articles[index]
        entry = article["entry"]
        post = review(state, post, entry)
    except (QuotaError, TemporaryError) as error:
        print(f"Gemini is not available now ({error}), will try again next run.")
        return

    summary = " ".join(entry.get("summary", "")[:100].split())
    if post is None:
        print("Still had errors after all review cycles, story skipped.")
        save_history(f"{entry.link} | {entry.title} | SKIPPED")
        return

    body = "\n".join(
        f"{emoji} {sentence}" for emoji, sentence in zip(EMOJIS, post["sentences"])
    )
    hashtags = post.get("hashtags", "")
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
    state["last_post"] = now
    state["posts"] = state.get("posts", 0) + 1
    save_history(f"{entry.link} | {entry.title} | {summary}")

    poll = clean_poll(post.get("poll"))
    since_poll = time_since(state, "last_poll")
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

    print("Posted successfully.")


def main():
    state = read_state()
    try:
        run(state)
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
