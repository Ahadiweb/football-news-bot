import calendar
import html
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone

import feedparser
import requests
from google import genai
from google.genai import types

MODEL = "gemini-3.5-flash-lite"
EDITOR_MODEL = "gemini-3.8-flash"
EMOJIS = ["📰", "🔥", "📌"]
STAT_EMOJIS = ["📊", "📈", "🔎"]

RSS_FEEDS = [
    {"name": "BBC Sport", "url": "https://feeds.bbci.co.uk/sport/football/rss.xml"},
    {"name": "Sky Sports", "url": "https://www.skysports.com/rss/11095"},
    {"name": "CBS Sports", "url": "https://www.cbssports.com/rss/headlines/soccer/"},
    {"name": "The Independent", "url": "https://www.independent.co.uk/sport/football/rss"},
    {"name": "The Telegraph", "url": "https://www.telegraph.co.uk/football/rss.xml"},
    {"name": "ESPN FC", "url": "https://www.espn.com/espn/rss/soccer/news"},
    {"name": "FourFourTwo", "url": "https://www.fourfourtwo.com/feeds/all"},
    {"name": "90min", "url": "https://www.90min.com/posts.rss"},
]

GLOSSARY = """
Manchester United / Man United = ማንችስተር ዩናይትድ
Manchester City / Man City = ማንችስተር ሲቲ
Liverpool = ሊቨርፑል
Arsenal = አርሰናል
Chelsea = ቼልሲ
Tottenham / Spurs = ቶተንሃም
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

COMPETITIONS = {
    "PL": ("Premier League", "ፕሪሚየር ሊግ", "#PremierLeague"),
    "PD": ("La Liga", "ላ ሊጋ", "#LaLiga"),
    "SA": ("Serie A", "ሴሪ ኤ", "#SerieA"),
    "BL1": ("Bundesliga", "ቡንደስሊጋ", "#Bundesliga"),
    "FL1": ("Ligue 1", "ሊግ 1", "#Ligue1"),
    "CL": ("Champions League", "ቻምፒዮንስ ሊግ", "#ChampionsLeague"),
}
LEAGUE_CODES = ["PL", "PD", "SA", "BL1", "FL1"]
FD_BASE = "https://api.football-data.org/v4"

EAT = timezone(timedelta(hours=3))
SCHEDULE = {
    "09:00": "stats",
    "11:30": "stats",
    "12:00": "doc",
    "14:30": "results",
    "15:00": "stats",
    "16:30": "results",
    "17:30": "stats",
    "18:30": "results",
    "20:00": "doc",
    "20:30": "results",
    "21:30": "results",
    "22:00": "stats",
    "22:30": "results",
    "23:30": "results",
    "00:30": "results",
    "01:30": "results",
}

RETRY_WAITS = [8, 20, 40]
BUSY_WORDS = ["503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED", "timed out", "Timeout", "DEADLINE"]
MAX_CYCLES = 4
DAILY_BUDGET = 500
PER_FEED = 8
HISTORY_LINES = 200
MIN_POST_GAP = timedelta(minutes=25)
MIN_POLL_GAP = timedelta(hours=4)
MAX_AGE = timedelta(hours=5)
DOC_AGE = timedelta(hours=12)
RESULT_AGE = timedelta(hours=9)
DOC_LIMIT = 3200

HISTORY_FILE = "history.txt"
STATE_FILE = "state.json"
LEGACY_FILE = "last_post.txt"
SIGNATURE = "AHADI Agent | የእግር ኳስ ወኪል"
ATTRIBUTION = "Football data provided by the Football-Data.org API"
HEADERS = {"User-Agent": "Mozilla/5.0"}


class QuotaError(Exception):
    pass


class TemporaryError(Exception):
    pass


class DataUnavailable(Exception):
    pass


class Item:
    def __init__(self, title, summary="", link=""):
        self.title = title
        self.summary = summary
        self.link = link

    def get(self, key, default=""):
        return getattr(self, key, default)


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
        json.dump(state, f, ensure_ascii=False)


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


def ask_any(state, prompt, models):
    for model in models:
        try:
            return ask_gemini(state, model, prompt)
        except (QuotaError, TemporaryError):
            continue
    raise TemporaryError("no model answered")


def get_articles(history, max_age=MAX_AGE, skip_posted=True, per_feed=PER_FEED):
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
        for entry in entries[:25]:
            if found >= per_feed:
                break
            if entry.get("published_parsed"):
                published = datetime.fromtimestamp(
                    calendar.timegm(entry.published_parsed), timezone.utc
                )
                if now - published > max_age:
                    continue
            if skip_posted and entry.link in posted:
                continue
            title = entry.title.lower()
            if any(word in title for word in SKIP_WORDS):
                continue
            articles.append({"source": feed["name"], "entry": entry})
            found += 1
        print(f"{feed['name']}: {len(entries)} read, {found} usable")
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
    try:
        return ask_any(state, prompt, (MODEL, EDITOR_MODEL))
    except TemporaryError:
        raise TemporaryError("write")


def is_duplicate(state, article, history):
    entry = article["entry"]
    recent = "\n".join(line.split(" | ", 1)[-1] for line in history[-40:])
    prompt = f"""
Candidate story:
[{article['source']}] {entry.title} - {entry.get('summary', '')[:300]}

Stories already posted on the channel:
{recent}

Is the candidate about the same event, quote, transfer, injury, result or announcement
as any posted story, even if it comes from another source, has a different title,
or adds a small new detail? Answer true only for the same underlying news.
A different story about the same team or player is not a duplicate.

Return JSON: {{"duplicate": true or false, "matches": "short note"}}
"""
    try:
        result = ask_any(state, prompt, (MODEL, EDITOR_MODEL))
    except TemporaryError:
        raise TemporaryError("duplicate check")
    return result.get("duplicate") is True


def local_problems(post, limit=600):
    problems = []
    for text in [post.get("headline", "")] + list(post.get("sentences", [])):
        letters = [c for c in str(text) if c.isalpha()]
        if not letters:
            problems.append("An empty line.")
            continue
        ethiopic = [c for c in letters if "ሀ" <= c <= "፿"]
        if len(ethiopic) / len(letters) < 0.8:
            problems.append(f"This text is not mainly Amharic: {text}")
    if sum(len(str(s)) for s in post.get("sentences", [])) > limit:
        problems.append("The text is too long.")
    return problems


def review(state, post, original, limit=600, note=""):
    for cycle in range(1, MAX_CYCLES + 1):
        draft = json.dumps(
            {
                "headline": post["headline"],
                "sentences": post["sentences"],
                "poll": post.get("poll"),
            },
            ensure_ascii=False,
        )
        found = local_problems(post, limit)
        prompt = f"""
You are a strict Amharic news editor and fact-checker.
{note}
Original material:
{original}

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
5. Poll: proofread it and make sure it does not state anything false. If there is no poll, keep it null.

Return JSON with these keys:
"ok": true only if the draft needed no change, otherwise false
"problems": list of short English notes about what you changed
"headline", "sentences", "poll": the corrected version
"""
        try:
            result = ask_any(state, prompt, (EDITOR_MODEL, MODEL))
        except TemporaryError:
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
        if (result.get("ok") is True or unchanged) and not local_problems(post, limit):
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


def publish(state, text, preview=None):
    if preview:
        options = {"url": preview, "prefer_large_media": True, "show_above_text": True}
    else:
        options = {"is_disabled": True}
    result = send_telegram("sendMessage", {"text": text, "link_preview_options": options})
    if not result.ok:
        raise RuntimeError(f"Telegram error: {result.text}")
    state["last_post"] = datetime.now(timezone.utc).isoformat()
    state["posts"] = state.get("posts", 0) + 1


def hashtag_text(post):
    hashtags = post.get("hashtags", "")
    if isinstance(hashtags, list):
        hashtags = " ".join(hashtags)
    return hashtags


def football_data(path, params=None):
    key = os.environ.get("FOOTBALL_DATA_KEY")
    if not key:
        print("FOOTBALL_DATA_KEY is missing, this post type is skipped.")
        raise DataUnavailable("no football data key")
    try:
        response = requests.get(
            FD_BASE + path,
            headers={"X-Auth-Token": key},
            params=params,
            timeout=20,
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as error:
        print(f"football-data failed: {str(error)[:120]}")
        raise DataUnavailable("football data")


def amharic_names(state, names):
    known = state.setdefault("names", {})
    missing = [n for n in names if n not in known]
    if missing:
        prompt = f"""
Write these football team names in natural Amharic, as Ethiopian football media write them.
Use these exact names where they apply:
{GLOSSARY}
Team names: {json.dumps(missing, ensure_ascii=False)}
Return a JSON object that maps each English name to its Amharic spelling.
Use only Amharic letters, spaces and digits in the values.
"""
        result = ask_any(state, prompt, (EDITOR_MODEL, MODEL))
        for name in missing:
            value = str(result.get(name, "")).strip()
            letters = [c for c in value if c.isalpha()]
            ethiopic = [c for c in letters if "ሀ" <= c <= "፿"]
            if letters and len(ethiopic) / len(letters) >= 0.8:
                known[name] = value
    if any(n not in known for n in names):
        raise TemporaryError("team names")
    return {n: known[n] for n in names}


def run_results(state):
    now = datetime.now(timezone.utc)
    data = football_data(
        "/matches",
        {
            "competitions": ",".join(COMPETITIONS),
            "status": "FINISHED",
            "dateFrom": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
            "dateTo": now.strftime("%Y-%m-%d"),
        },
    )
    posted = set(state.get("results_posted", []))
    groups = {}
    for match in data.get("matches", []):
        full = (match.get("score") or {}).get("fullTime") or {}
        if match["id"] in posted or full.get("home") is None or full.get("away") is None:
            continue
        started = datetime.fromisoformat(match["utcDate"].replace("Z", "+00:00"))
        if now - started > RESULT_AGE:
            continue
        code = (match.get("competition") or {}).get("code")
        if code in COMPETITIONS:
            groups.setdefault(code, []).append(match)
    if not groups:
        print("No new finished matches.")
        return False
    code = max(groups, key=lambda c: len(groups[c]))
    matches = sorted(groups[code], key=lambda m: m["utcDate"])[:10]

    def team(side):
        return side.get("shortName") or side.get("name")

    names = sorted({team(m["homeTeam"]) for m in matches} | {team(m["awayTeam"]) for m in matches})
    am = amharic_names(state, names)
    english, amharic, tag = COMPETITIONS[code]
    lines = []
    for m in matches:
        full = m["score"]["fullTime"]
        lines.append(
            f"⚽ {html.escape(am[team(m['homeTeam'])])} {full['home']} - {full['away']} "
            f"{html.escape(am[team(m['awayTeam'])])}"
        )
    text = (
        f"<b>🏁 {html.escape(amharic)} | ውጤቶች</b>\n\n"
        + "\n".join(lines)
        + f"\n\n{tag} #ውጤቶች\n\n📡 {ATTRIBUTION}\n✍️ {SIGNATURE}"
    )
    publish(state, text)
    state["results_posted"] = (list(posted) + [m["id"] for m in matches])[-400:]
    print(f"Posted {len(matches)} results for {english}.")
    return True


def league_facts(code):
    english = COMPETITIONS[code][0]
    standings = football_data(f"/competitions/{code}/standings")
    table = []
    for block in standings.get("standings", []):
        if block.get("type") == "TOTAL":
            table = block.get("table", [])
            break
    facts = []
    rows = [r for r in table if r.get("playedGames", 0) >= 5]
    if len(rows) >= 2:
        first, second = rows[0], rows[1]
        gap = first["points"] - second["points"]
        if gap:
            gap_text = f"{gap} points ahead of {second['team']['shortName']}"
        else:
            gap_text = f"level on points with {second['team']['shortName']}"
        facts.append(
            f"{first['team']['shortName']} lead the {english} with {first['points']} points "
            f"from {first['playedGames']} matches, {gap_text}."
        )
        attack = max(rows, key=lambda r: r["goalsFor"])
        facts.append(
            f"{attack['team']['shortName']} have scored {attack['goalsFor']} goals in "
            f"{attack['playedGames']} matches, the most in the {english}."
        )
        defence = min(rows, key=lambda r: r["goalsAgainst"])
        facts.append(
            f"{defence['team']['shortName']} have conceded only {defence['goalsAgainst']} goals in "
            f"{defence['playedGames']} matches, the fewest in the {english}."
        )
        fewest = min(rows, key=lambda r: r["lost"])
        facts.append(
            f"{fewest['team']['shortName']} have lost only {fewest['lost']} of their "
            f"{fewest['playedGames']} {english} matches (won {fewest['won']}, drawn {fewest['draw']})."
        )
        last = rows[-1]
        facts.append(
            f"{last['team']['shortName']} are bottom of the {english} with {last['points']} points "
            f"from {last['playedGames']} matches."
        )
    scorers = football_data(f"/competitions/{code}/scorers", {"limit": 5}).get("scorers", [])
    if scorers:
        top = scorers[0]
        facts.append(
            f"{top['player']['name']} ({top['team']['shortName']}) leads the {english} "
            f"scoring charts with {top['goals']} goals."
        )
    if len(scorers) >= 3:
        names = ", ".join(f"{s['player']['name']} ({s['goals']})" for s in scorers[:3])
        facts.append(f"{english} top scorers: {names}.")
    return facts


def run_stats(state):
    done = state.setdefault("stats_posted", [])
    leagues = LEAGUE_CODES[:]
    random.shuffle(leagues)
    for code in leagues[:2]:
        fresh = [f for f in league_facts(code) if f not in done]
        if not fresh:
            continue
        chosen = random.sample(fresh, min(2, len(fresh)))
        original = "\n".join(chosen)
        prompt = f"""
You write Opta-style football statistics posts in Amharic for a Telegram channel.

Verified facts (use only these, never add numbers or claims):
{original}

Write in natural, correct Amharic. Use these Amharic names exactly:
{GLOSSARY}
Write other player and club names in Amharic letters, spelled the same way every time.
Keep every number exactly as given. Make it short and punchy.

Return JSON with these keys:
"headline": short Amharic headline without emojis
"sentences": list of 1-3 short Amharic sentences without emojis, one idea each, under 400 characters in total
"hashtags": 2-3 hashtags
"""
        post = ask_any(state, prompt, (MODEL, EDITOR_MODEL))
        post["poll"] = None
        post = review(state, post, original, note="These are verified statistics.")
        if post is None:
            print("Stats post still had errors, skipped.")
            done.extend(chosen)
            return False
        body = "\n".join(
            f"{emoji} {sentence}" for emoji, sentence in zip(STAT_EMOJIS, post["sentences"])
        )
        text = (
            f"<b>📊 {html.escape(post['headline'])}</b>\n\n"
            f"{html.escape(body)}\n\n"
            f"{html.escape(hashtag_text(post))} #Stats\n\n"
            f"📡 {ATTRIBUTION}\n✍️ {SIGNATURE}"
        )
        publish(state, text)
        done.extend(chosen)
        state["stats_posted"] = done[-300:]
        print("Stats post sent.")
        return True
    print("No fresh stats.")
    return False


def run_doc(state):
    history = read_history()
    articles = get_articles(history, max_age=DOC_AGE, skip_posted=False, per_feed=10)
    if len(articles) < 3:
        print("Not enough material for a documentary.")
        return False
    items = "\n".join(
        f"{i}. [{a['source']}] {a['entry'].title} - {a['entry'].get('summary', '')[:300]}"
        for i, a in enumerate(articles)
    )
    recent_docs = "\n".join(state.get("docs", [])[-20:]) or "none"
    prompt = f"""
You are a football writer making a short documentary-style analysis in Amharic for a Telegram channel.

Items from several news sources:
{items}

Documentary topics already published (do not repeat them):
{recent_docs}

Choose one topic that at least 2 items from different sources cover (a big match, a major story, a manager or team situation).
If no topic is covered by 2 or more different sources, return {{"indexes": []}}.

Write 5 or 6 short paragraphs in natural, correct Amharic, each 2 or 3 sentences:
1. an opening that hooks the reader
2. what happened, with the key facts
3. more details from the different sources
4. context or tactics, only if the items mention them
5. analysis: what it could mean, clearly written as analysis and opinion, not as a new fact
6. a closing thought

Use only facts from the chosen items. Never invent scores, numbers, quotes or tactics.
Combine the sources into one story in your own words, do not translate any item sentence by sentence.
Use these Amharic names exactly:
{GLOSSARY}
Write other player and club names in Amharic letters, spelled the same way every time.
No emojis. Total under 2600 characters.

Return JSON with these keys:
"indexes": list of the item numbers you used
"topic": short English topic name
"headline": short Amharic headline without emojis
"sentences": list of the 5-6 paragraphs, each as one string
"hashtags": 2-3 hashtags
"""
    post = ask_any(state, prompt, (EDITOR_MODEL, MODEL))
    indexes = [i for i in post.get("indexes", []) if isinstance(i, int) and 0 <= i < len(articles)]
    sources = {articles[i]["source"] for i in indexes}
    if len(indexes) < 2 or len(sources) < 2 or not post.get("sentences"):
        print("No topic covered by two sources.")
        return False
    used = [articles[i] for i in indexes][:6]
    original = "\n".join(
        f"[{a['source']}] {a['entry'].title} - {a['entry'].get('summary', '')[:400]}" for a in used
    )
    post["poll"] = None
    post = review(
        state,
        post,
        original,
        limit=DOC_LIMIT,
        note="The draft is a multi-paragraph analysis. 'sentences' holds the paragraphs. Opinion is allowed only when clearly written as analysis.",
    )
    if post is None:
        print("Documentary still had errors, skipped.")
        return False
    links = []
    seen = set()
    for a in used:
        if a["source"] in seen:
            continue
        seen.add(a["source"])
        links.append(f"<a href=\"{html.escape(a['entry'].link)}\">{html.escape(a['source'])}</a>")
    paragraphs = "\n\n".join(html.escape(str(p)) for p in post["sentences"])
    text = (
        f"<b>📝 {html.escape(post['headline'])}</b>\n\n"
        f"{paragraphs}\n\n"
        f"🔗 ምንጮች: {' · '.join(links)}\n\n"
        f"{html.escape(hashtag_text(post))} #ትንታኔ\n\n"
        f"✍️ {SIGNATURE}"
    )
    if len(text) > 4000:
        print("Documentary is too long for Telegram, skipped.")
        return False
    publish(state, text)
    topic = str(post.get("topic") or post["headline"])
    state["docs"] = (state.get("docs", []) + [topic])[-30:]
    for a in used:
        save_history(f"{a['entry'].link} | DOC: {topic} | covered by a documentary")
    print("Documentary sent.")
    return True


def run_news(state, scheduled):
    history = read_history()
    articles = get_articles(history)
    if not articles:
        print("No new stories.")
        return

    for _ in range(3):
        post = write_post(state, articles, history)
        index = int(post["index"])
        if not 0 <= index < len(articles):
            print("No important new story.")
            return
        article = articles[index]
        entry = article["entry"]
        if not is_duplicate(state, article, history):
            break
        print(f"Duplicate story skipped: {entry.title}")
        save_history(f"{entry.link} | {entry.title} | DUPLICATE")
        history = read_history()
        del articles[index]
        if not articles:
            print("No new stories.")
            return
    else:
        print("Only duplicate stories found.")
        return

    original = f"{entry.title} - {entry.get('summary', '')[:400]}"
    post = review(state, post, original)
    summary = " ".join(entry.get("summary", "")[:160].split())
    if post is None:
        print("Still had errors after all review cycles, story skipped.")
        save_history(f"{entry.link} | {entry.title} | SKIPPED")
        return

    body = "\n".join(
        f"{emoji} {sentence}" for emoji, sentence in zip(EMOJIS, post["sentences"])
    )
    text = (
        f"<b>⚽ {html.escape(post['headline'])}</b>\n\n"
        f"{html.escape(body)}\n\n"
        f"🔗 <a href=\"{html.escape(entry.link)}\">ሙሉውን ያንብቡ - {article['source']}</a>\n\n"
        f"{html.escape(hashtag_text(post))}\n\n"
        f"✍️ {SIGNATURE}"
    )
    publish(state, text, preview=entry.link)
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
            state["last_poll"] = datetime.now(timezone.utc).isoformat()
            print("Poll sent.")
        else:
            print(f"Poll failed: {poll_result.text}")

    print("Posted successfully.")


HANDLERS = {"results": run_results, "stats": run_stats, "doc": run_doc}


def slot_kind(now):
    forced = os.environ.get("FORCE_TYPE", "").strip()
    if os.environ.get("FORCE") == "true" and forced in ("news", *HANDLERS):
        return forced
    local = now.astimezone(EAT)
    slot = f"{local.hour:02d}:{30 if local.minute >= 30 else 0:02d}"
    return SCHEDULE.get(slot, "news")


def run(state):
    scheduled = os.environ.get("FORCE") != "true"

    since_post = time_since(state, "last_post")
    if scheduled and since_post is not None and since_post < MIN_POST_GAP:
        print("Posted recently, skipping.")
        return

    kind = slot_kind(datetime.now(timezone.utc))
    print(f"Post type for this slot: {kind}")
    try:
        if kind in HANDLERS:
            try:
                if HANDLERS[kind](state):
                    return
            except DataUnavailable:
                pass
        if kind != "news":
            print("Nothing for that type now, posting news instead.")
        run_news(state, scheduled)
    except (QuotaError, TemporaryError) as error:
        print(f"Not available now ({error}), will try again next run.")


def main():
    state = read_state()
    try:
        run(state)
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
