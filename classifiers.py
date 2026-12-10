"""Shared Polymarket metadata and SQLite schema."""

import datetime
from pathlib import Path
import re
import sqlite3

SPORT = "Спорт и киберспорт"
POLITICS = "Политика и макро"
CRYPTO = "Крипта"
TECH = "ИИ и технологии"
OTHER = "Культура и прочее"

SPORTS_RE = re.compile(
    r"\b(?:nba|wnba|nfl|nhl|mlb|ufc|mma|mls|epl|atp|wta|tennis|soccer|football|"
    r"basketball|baseball|hockey|cricket|rugby|f1|formula 1|cs2|counter[ -]strike|"
    r"dota|lol|league[ -]of[ -]legends|valorant|ncaa|esports?|vs\.?|o/u|"
    r"over/under|spread|handicap|moneyline|premier[ -]league|champions[ -]league|"
    r"europa[ -]league|la[ -]liga|serie[ -]a|bundesliga|ligue[ -]1|world[ -]cup|"
    r"uefa|fifa|boxing|golf|pga|nascar|grand[ -]prix|playoffs?|super[ -]bowl|"
    r"world[ -]series|stanley[ -]cup|fc|cf|afc|cfc|ssc|rcd|psg|real[ -]madrid|"
    r"barcelona|atletico|sevilla|betis|villarreal|valencia|inter[ -]milan|"
    r"ac[ -]milan|juventus|as[ -]roma|napoli|lazio|atalanta|fiorentina|arsenal|"
    r"chelsea|liverpool|manchester[ -](?:united|city)|tottenham|newcastle|"
    r"aston[ -]villa|bayern|dortmund|leipzig|leverkusen|ajax|feyenoord|psv|"
    r"benfica|porto|sporting[ -]cp|celtic|rangers|galatasaray|fenerbahce|"
    r"besiktas|olympique|marseille|lyon|monaco|end in a draw|"
    r"both teams to score|clean sheet|exact score|anytime goalscorer|first goal|halftime|full[ -]?time|fk|sk|pfk|rsc|tsg|cska)\b"
)
MATCH_WIN_RE = re.compile(r"\bwin on 202\d-\d{2}-\d{2}\b")
POLITICS_GUARD_RE = re.compile(
    r"\b(?:election|primary|referendum|senate|congress|president|governor|mayor)\b"
)
COINS = r"\b(?:btc|bitcoin|eth|ethereum|sol|solana|xrp|ripple|doge|dogecoin|bnb|hype|hyperliquid|ada|cardano|avax|avalanche)\b"
UPDOWN_RE = re.compile(
    r"\b(?:up[ -]+or[ -]+down|up[ -]?down)\b|"
    r"\b\d{1,2}:\d{2}\s*(?:am|pm)\s*[-–—]\s*\d{1,2}:\d{2}\s*(?:am|pm)\b"
)


def classify_category(title: str, event_slug: str) -> str:
    text = f"{title} {event_slug}".lower()
    if SPORTS_RE.search(text) or (
        MATCH_WIN_RE.search(text) and not POLITICS_GUARD_RE.search(text)
    ):
        return SPORT
    if re.search(COINS + r"|\b(?:crypto|token|airdrop|blockchain|defi|stablecoin)\b", text):
        return CRYPTO
    if re.search(
        r"\b(?:election|president|trump|biden|congress|senate|fed|fomc|inflation|"
        r"gdp|cpi|recession|rates|tariffs?|government|ukraine|russia|ceasefire|"
        r"israel|iran|parliament|governor|prime[ -]minister|unemployment)\b", text
    ):
        return POLITICS
    if re.search(
        r"\b(?:ai|openai|chatgpt|gpt|anthropic|claude|gemini|deepseek|"
        r"nvidia|apple|google|microsoft|spacex|robotics|technology|tech|"
        r"h100|h200|b200|gb200|gpu|ornn|semiconductor|llm)\b", text
    ):
        return TECH
    return OTHER


WEATHER_RE = re.compile(
    r"\b(?:highest temperature|lowest temperature|temperature in|"
    r"rainfall|snowfall|precipitation|inches of (?:rain|snow)|"
    r"hurricane|typhoon|cyclone|tropical storm|weather)\b|°\s*[cf]\b"
)


def is_weather_market(title: str, event_slug: str) -> bool:
    text = re.sub(r"[-_\s]+", " ", f"{title} {event_slug}".lower())
    return bool(WEATHER_RE.search(text))


def is_updown_market(title: str, event_slug: str) -> bool:
    text = f"{title} {event_slug}".lower()
    return bool(UPDOWN_RE.search(text) and re.search(COINS + r"|\bcrypto\b", text))


def get_correlation_group(title: str, event_slug: str) -> str:
    text = f"{title} {event_slug}".lower()
    if re.search(r"\b(?:price|above|below|reach|hit|dip|trade|close)\b|\$\s*\d", text):
        for ticker, name in (("btc", "bitcoin"), ("eth", "ethereum"), ("sol", "solana")):
            if re.search(rf"\b(?:{ticker}|{name})\b", text):
                return f"macro:{ticker}-price"
    if re.search(r"\b(?:fed|fomc|federal[ -]reserve)\b", text) and re.search(
        r"\b(?:rates?|cut|cuts|hike|decision|bps)\b", text
    ):
        return "macro:fed-rates"
    if re.search(r"\b(?:time|poty)\b", text) and re.search(
        r"\b(?:person[ -]+of[ -]+the[ -]+year|poty)\b", text
    ):
        return "culture:time-poty"
    if "ceasefire" in text and re.search(r"\b(?:russia|russian|ukraine|ukrainian|ru-ua)\b", text):
        return "politics:ru-ua-ceasefire"
    return event_slug.strip().lower() or " ".join(re.findall(r"\w+", title.lower()))


def parse_iso_to_unix(value: str) -> int | None:
    try:
        if not isinstance(value, str):
            return None
        dt = datetime.datetime.fromisoformat(value.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return int(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def fix_mojibake(s: str) -> str:
    if not any(marker in s for marker in ("Ã", "Â", "â", "Ð", "Ñ", "ð", "ï")):
        return s
    for encoding in ("latin-1", "cp1252"):
        try:
            return s.encode(encoding).decode("utf-8")
        except UnicodeError:
            pass
    return s


BINARY_RELEASE_RE = re.compile(
    r"\b(?:unemployment|cpi|inflation|jobs report|nonfarm|payrolls?|gdp|fomc|"
    r"interest rates?|rate decisions?|mayoral|elections?|primary|ballots?|referendums?|"
    r"arena score|leaderboards?|benchmarks?|titled tuesday|tournaments?|grand prix|"
    r"earnings|box office|awards?|oscars?|grammys?|emmys?)\b"
)


def has_binary_release_risk(title: str, event_slug: str) -> str | None:
    text = re.sub(r"[-_\s]+", " ", f"{title} {event_slug}".lower())
    match = BINARY_RELEASE_RE.search(text)
    return match.group() if match else None


UMA_RISK_RE = re.compile(
    r"consensus of credible (?:reporting|sources)|"
    r"\b50[- /]50\b|resolves? to 50%|"
    r"sole discretion|"
    r"\bde facto\b|military offensive|intended to establish control|"
    r"definitively states"
)


def audit_resolution_description(description: str) -> str | None:
    """Flag subjective or 50/50 UMA Oracle resolution clauses dangerous for tail Maker bids."""
    if not isinstance(description, str) or not description.strip():
        return None
    text = re.sub(r"\s+", " ", description.lower())
    match = UMA_RISK_RE.search(text)
    return match.group() if match else None
