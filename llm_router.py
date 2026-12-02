import asyncio
import json
import logging
import re
import unicodedata
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import requests
from telegram import InlineQueryResultArticle

from calculator import crypto_calculator
from coin import get_coin_info, is_known_coin, resolve_coin_ids
from historical import generate_historical_pricing_list
from multicurrency import generate_multi_currency_list
from news import get_news_list
from retrieve_tokens import get_token
from stats import get_stats_list
from ticker import DEFAULT_COINS, generate_ticker_list
from top import get_top_cryptocurrencies

logger = logging.getLogger(__name__)

MODEL = "gemini-3.5-flash-lite"
CONNECT_TIMEOUT = 4.0
READ_TIMEOUT = 8.0
MAX_TOP_LIST_SIZE = 49
DEFAULT_TOP_LIST_SIZE = 40
MAX_MULTICURRENCY_COINS = 10
CACHE_SIZE = 512
_cache = OrderedDict()

ROUTES = (
    "coin",
    "multicurrency",
    "crypto_to_usd",
    "usd_to_crypto",
    "historical",
    "top",
    "stats",
    "news",
    "ticker",
    "unknown",
)

UNKNOWN = {"route": "unknown"}
DISABLED_ROUTES = {}

_session = None
_session_unavailable = False


def build_system_prompt(today):
    """Build the routing instructions. Today's date is injected so relative dates can be resolved."""
    yesterday = (today - timedelta(days=1)).isoformat()

    return f"""Route a cryptocurrency bot query (in any language) to one feature. Today is {today.isoformat()} (UTC).

coin: one coin. multicurrency: several coins. top: ranked list (limit).
stats: whole market. historical: one coin on a past date (date).
news: news, headlines, articles, press, or updates (even if "crypto" is omitted, or in any language).
crypto_to_usd: what an amount OF COIN is worth in dollars (amount = coin quantity).
usd_to_crypto: what a DOLLAR amount buys (amount = dollars).
ticker: a live updating pinned message, constantly updating message, or price ticker for one or more coins.
unknown: anything else, or when unsure.

If the user asks for a "ticker" or pinned message at all, ALWAYS use the ticker route.
If the user asks for news, headlines, articles, or updates (general, market-wide, or coin-specific, in any language—e.g. "latest headlines", "noticias", "actualités", "bitcoin news"), ALWAYS use the news route.
If the number is money ($, dollars, bucks) use usd_to_crypto; if it counts coins use crypto_to_usd.
A conversion needs a quantity the user actually wrote. No quantity means coin, never a conversion.
Always include "coins" ([] if none), using English coin names or ticker symbols. Never invent a coin.
Dates must be past, YYYY-MM-DD. Reply ONLY with a single JSON object and no other text.

"generate a constantly updating message for btc" {{"route":"ticker","coins":["btc"]}}
"start a ticker for btc and eth" {{"route":"ticker","coins":["btc","eth"]}}
"half a bitcoin in dollars" {{"route":"crypto_to_usd","coins":["bitcoin"],"amount":0.5}}
"what do I get for 500 bucks of eth" {{"route":"usd_to_crypto","coins":["ETH"],"amount":500}}
"bitcoin price yesterday" {{"route":"historical","coins":["bitcoin"],"date":"{yesterday}"}}
"20 biggest coins" {{"route":"top","coins":[],"limit":20}}
"how is the market doing" {{"route":"stats","coins":[]}}
"what's litecoin's 24 hour percent change" {{"route":"coin","coins":["litecoin"]}}
"what's ethereum's market cap" {{"route":"coin","coins":["ethereum"]}}
"anything happening in crypto" {{"route":"news","coins":[]}}
"latest headlines" {{"route":"news","coins":[]}}
"noticias de crypto" {{"route":"news","coins":[]}}
"bitcoin news" {{"route":"news","coins":[]}}
"compare bitcoin and solana" {{"route":"multicurrency","coins":["bitcoin","solana"]}}
"tell me about dogecoin" {{"route":"coin","coins":["dogecoin"]}}
"bitcoin today" {{"route":"coin","coins":["bitcoin"]}}
"hey there" {{"route":"unknown","coins":[]}}"""


def get_session():
    global _session, _session_unavailable

    if _session_unavailable:
        return None

    if _session is None:
        token = get_token("gemini")
        if not token:
            logger.warning(
                "No GEMINI_TOKEN found in the environment or .env file. "
                "Natural language query routing is disabled."
            )
            _session_unavailable = True
            return None

        session = requests.Session()
        session.headers.update(
            {
                "x-goog-api-key": token,
                "Content-Type": "application/json",
            }
        )
        _session = session

    return _session


def build_cache_key(query, today):
    """Key routing decisions by date, so that relative dates do not survive past midnight."""
    return (today.isoformat(), query.strip().lower())


def is_cached(query):
    """Return True if this query's route is already known and needs no request to answer."""
    today = datetime.now(timezone.utc).date()
    return build_cache_key(query, today) in _cache


# Classify a natural language query, returning a validated route dictionary
async def route_query(query):
    today = datetime.now(timezone.utc).date()
    cache_key = build_cache_key(query, today)

    if cache_key in _cache:
        _cache.move_to_end(cache_key)
        logger.debug("Routing %r from cache; no Gemini API call made.", query)
        return _cache[cache_key]

    parsed = await request_route(query, today)
    result = validate_route(parsed, today, query)

    # Only cache decisions the model actually made
    if parsed is not None:
        _cache[cache_key] = result
        _cache.move_to_end(cache_key)
        if len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)

    return result


# Parse the model's reply, either JSON or markdown
def extract_json(text):
    if not isinstance(text, str):
        raise TypeError(f"expected a string reply, got {type(text).__name__}")

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Fall back to the outermost {...} in the reply.
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise json.JSONDecodeError("no JSON object in reply", text, 0)

    return json.loads(match.group(0))


def _extract_response_text(data):
    parts = data["candidates"][0]["content"]["parts"]
    texts = [
        part["text"]
        for part in parts
        if isinstance(part, dict) and not part.get("thought") and isinstance(part.get("text"), str)
    ]
    if not texts:
        raise ValueError("no text part in generateContent response")
    return "\n".join(texts)


def _build_generation_config(model):
    config = {
        "temperature": 0,
        "maxOutputTokens": 256,
    }
    if model.startswith("gemini-"):
        config["responseMimeType"] = "application/json"
    if model.startswith("gemini-3"):
        config["thinkingConfig"] = {"thinkingLevel": "minimal"}
    elif model.startswith("gemini-4"):
        config["thinkingConfig"] = {"thinkingLevel": "low"}
    return config


def _post_generate_content_sync(session, payload):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    response = session.post(url, json=payload, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    response.raise_for_status()
    return response.json()


async def request_route(query, today):
    session = get_session()
    if session is None:
        return None

    payload = {
        "system_instruction": {
            "parts": [{"text": build_system_prompt(today)}],
        },
        "contents": [
            {
                "role": "user",
                "parts": [{"text": query}],
            },
        ],
        "generationConfig": _build_generation_config(MODEL),
    }

    try:
        data = await asyncio.to_thread(_post_generate_content_sync, session, payload)
        content = _extract_response_text(data)
        return extract_json(content)
    except requests.ConnectTimeout:
        logger.warning(
            "Gemini API connection timed out after %ss (cannot reach generativelanguage.googleapis.com)",
            CONNECT_TIMEOUT,
        )
        return None
    except requests.ReadTimeout:
        logger.warning(
            "Gemini API read timed out after %ss waiting for %s",
            READ_TIMEOUT,
            MODEL,
        )
        return None
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        body = exc.response.text[:300] if exc.response is not None else ""
        if status == 429:
            logger.warning("Gemini API rate limit reached: %s", body)
        else:
            logger.warning("Gemini API HTTP %s error: %s", status, body)
        return None
    except (
        json.JSONDecodeError,
        TypeError,
        ValueError,
        AttributeError,
        IndexError,
        KeyError,
    ) as exc:
        logger.warning("Gemini API returned an unreadable routing response: %s", exc)
        return None
    except Exception as exc:
        logger.warning("Gemini API routing failed (%s): %s", type(exc).__name__, exc)
        return None


# Words that state a quantity without using a digit (English + common multilingual forms)
NUMBER_WORDS = frozenset(
    "a an one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty "
    "ninety hundred thousand million billion trillion half quarter third dozen couple "
    "un una uno dos tres cuatro cinco diez cien mil medio media mitad "
    "demi moitie deux trois cinq dix cent mille "
    "ein eine zwei drei funf zehn halb halbe "
    "um uma dois meia meio metade "
    "пол половина один два".split()
)


def _has_numeric_char(query):
    for ch in query:
        if ch.isdigit() or ch == "半":
            return True
        try:
            unicodedata.numeric(ch)
            return True
        except (TypeError, ValueError):
            continue
    return False


def states_a_quantity(query):
    """Return True if the query actually names an amount to convert."""
    if _has_numeric_char(query):
        return True

    tokens = set(re.findall(r"[^\W\d_]+", query.lower()))
    return bool(tokens & NUMBER_WORDS)


# Re-check everything the model produced before any of it reaches the rest of the bot
def validate_route(parsed, today, query=""):
    if not isinstance(parsed, dict):
        return UNKNOWN

    route = parsed.get("route")
    if route not in ROUTES or route == "unknown":
        return UNKNOWN

    if route in ("stats", "news"):
        return {"route": route}

    if route == "top":
        limit = parsed.get("limit")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            limit = DEFAULT_TOP_LIST_SIZE
        return {"route": "top", "limit": min(limit, MAX_TOP_LIST_SIZE)}

    raw_coins = parsed.get("coins")
    if not isinstance(raw_coins, list):
        return UNKNOWN

    coins = []
    seen = set()
    for entry in raw_coins:
        if not isinstance(entry, str):
            continue
        entry = entry.strip()
        if entry.lower() in seen or not is_known_coin(entry):
            continue
        seen.add(entry.lower())
        coins.append(entry)

    if not coins:
        if route == "ticker" and not raw_coins:
            return {"route": "ticker", "coins": list(DEFAULT_COINS)}
        return UNKNOWN

    if route == "multicurrency":
        # A "comparison" that survived validation with one coin is really a single coin lookup.
        if len(coins) == 1:
            return {"route": "coin", "coins": coins}
        return {"route": "multicurrency", "coins": coins[:MAX_MULTICURRENCY_COINS]}

    if route == "ticker":
        return {"route": "ticker", "coins": coins}

    if route == "coin":
        return {"route": "coin", "coins": coins[:1]}

    if route in ("crypto_to_usd", "usd_to_crypto"):
        amount = parsed.get("amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount <= 0:
            return UNKNOWN

        if query and not states_a_quantity(query):
            return {"route": "coin", "coins": coins[:1]}

        return {"route": route, "coins": coins[:1], "amount": float(amount)}

    if route == "historical":
        raw_date = parsed.get("date")
        if not isinstance(raw_date, str):
            return UNKNOWN
        try:
            parsed_date = datetime.strptime(raw_date.strip(), "%Y-%m-%d").date()
        except ValueError:
            return UNKNOWN
        # Only completed days have historical open/high/low/close data.
        if parsed_date >= today:
            return UNKNOWN
        return {"route": "historical", "coins": coins[:1], "date": parsed_date}

    return UNKNOWN


def format_amount(amount):
    """Render an amount for the calculator, which re-parses it out of a query string."""
    formatted = f"{amount:.8f}".rstrip("0").rstrip(".")
    return formatted or "0"


def dispatch(parsed):
    route = parsed["route"]
    coins = parsed.get("coins", [])

    if route in DISABLED_ROUTES:
        return []

    if route == "stats":
        return get_stats_list()

    if route == "news":
        return get_news_list()

    if route == "top":
        return get_top_cryptocurrencies(parsed["limit"])

    if route == "ticker":
        return generate_ticker_list(coins)

    if route == "coin":
        return get_coin_info(coins[0])

    if route == "multicurrency":
        return generate_multi_currency_list(",".join(coins))

    if route == "crypto_to_usd":
        return crypto_calculator(f"{format_amount(parsed['amount'])} {coins[0]}", False)

    if route == "usd_to_crypto":
        return crypto_calculator(f"${format_amount(parsed['amount'])} {coins[0]}", True)

    if route == "historical":
        return generate_historical_pricing_list(coins[0], parsed["date"])

    return []


# Describe the model's interpretation in the user's own terms, for display above the results
def describe_route(parsed):
    route = parsed["route"]
    coins = parsed.get("coins", [])

    if route == "stats":
        return "overall cryptocurrency market statistics"

    if route == "news":
        return "the latest cryptocurrency news"

    if route == "top":
        return f"the top {parsed['limit']} cryptocurrencies"

    if route == "ticker":
        resolved = resolve_coin_ids(coins)
        clean_symbols = [sym for sym, _ in resolved] if resolved else coins
        return f"a live ticker for {', '.join(clean_symbols)}"

    if route == "coin":
        return f"information about {coins[0]}"

    if route == "multicurrency":
        return f"prices for {', '.join(coins)}"

    if route == "crypto_to_usd":
        return f"{format_amount(parsed['amount'])} {coins[0]} converted to U.S. dollars"

    if route == "usd_to_crypto":
        return f"${format_amount(parsed['amount'])} converted to {coins[0]}"

    if route == "historical":
        return f"the price of {coins[0]} on {parsed['date'].strftime('%B %d, %Y')}"

    return ""


def add_interpretation(results, parsed):
    description = describe_route(parsed)
    if not results or not description:
        return results

    interpretation = InlineQueryResultArticle(
        id=str(uuid4()),
        title=f"Interpreted as: {description}",
        description="Tap to send.",
        thumbnail_url="https://i.ibb.co/7JSfhJHX/Screenshot-2026-08-21-at-8-58-28-PM.png",
        input_message_content=results[0].input_message_content,
    )

    return [interpretation] + list(results)
