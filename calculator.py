import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests
from app import config as settings
import base64
import hashlib
import hmac


def sign_checksum(message, secret_key):
    return base64.b64encode(hmac.new(
        secret_key.encode(), message.encode(), hashlib.sha256
    ).digest()).decode()

logger = logging.getLogger(__name__)

RUN_SQL_TOOL_NAME = "run_sql"
CALC_TOOL_NAME = "calculate_bond"
FORCIBLE_TOOLS = {RUN_SQL_TOOL_NAME, CALC_TOOL_NAME}

DEFAULT_CALC_API_URL = "https://www.deridata.com/api/public/merchant/v1/calculator/"
DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"
LLM_TIMEOUT_SECONDS = 60
CALC_TIMEOUT_SECONDS = 60
RATE_LIMIT_RETRY_DELAY_SECONDS = 1.5


# ───────────────────────────── Config ─────────────────────────────

def _setting(name, default=""):
    """Reads a value from Django settings. Missing or empty values fall back to `default`."""
    value = getattr(settings, name, None)
    return value if value not in (None, "") else default


def is_tool_calling_enabled():
    """True only when the LLM key and all merchant calculator credentials are configured."""
    return all(
        _setting(name)
        for name in ("AI_CHAT_LLM_API_KEY", "CALC_MERCHANT_ID")
    )


# ───────────────────────────── Tool schemas ─────────────────────────────

# Wraps the EXISTING NL->SQL service. Its arguments are ignored: when the model picks it, the
# view runs the legacy flow with the user's original question, so DB answers stay exactly as before.
RUN_SQL_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": RUN_SQL_TOOL_NAME,
        "description": (
            "Look up data in the Deridata bond database: ISIN / issuer details, ratings, coupons, "
            "maturities, call/put dates, secondary trades, lists, filters and rankings of bonds. "
            "Use this for every question that is NOT pricing a single ISIN from a yield or price."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The user's question, as written.",
                },
            },
            "required": ["question"],
        },
    },
}

CALC_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": CALC_TOOL_NAME,
        "description": (
            "Call the Deridata bond calculator (merchant API) for a single ISIN. Computes "
            "clean price, dirty price, accrued interest and XIRR either from a supplied "
            "yield (yield_to_price=true) or from a supplied clean price (yield_to_price="
            "false), plus the full cashflow schedule. Use this whenever the user asks to "
            "price a bond from yield, derive yield from price, or get accrued interest / "
            "cashflows for a specific ISIN. Never compute these yourself. "
            "Important: a request containing a numeric price, such as '99.6281 price to call', "
            "is price mode: yield_to_price=false, clean_price=99.6281, selected_yield=ytc, "
            "and ytc is omitted."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "isin": {
                    "type": "string",
                    "description": "The bond ISIN, e.g. INE859C07196.",
                },
                "value_date": {
                    "type": "string",
                    "description": (
                        "Settlement/value date. The user may call it settlement date, valuation "
                        "date, val date, traded date, trade date, dealt or dlt; these all mean the "
                        "same field. Pass ONE of: an explicit date the user named, in YYYY-MM-DD "
                        "format; the literal string \"today\" if the user says 'today' or 'T'; the "
                        "literal string \"tomorrow\" if the user says 'tomorrow' or 'T+1'. Omit it "
                        "if the user gives no date (defaults to tomorrow). Never compute or guess an "
                        "actual date yourself."
                    ),
                },
                "amount": {
                    "type": "number",
                    "description": (
                        "Face value amount in Crores (Cr). The API always expects Crores. Convert "
                        "Lakh yourself: 1 Cr = 100 Lakh, so '2 lakh' -> 0.02 and '50 lakh' -> 0.5. If "
                        "the user said Cr/crore, use the number as-is. If the user omits the amount, "
                        "use amount=1 (the calculator amount is in Crores)."
                    ),
                },
                "yield_to_price": {
                    "type": "boolean",
                    "description": (
                        "true = compute price from a supplied yield (ytm/ytc/ytp); "
                        "false = compute yield/TC from a supplied clean_price. "
                        "If the user gives a price, including 'price to call', this MUST be false."
                    ),
                },
                "selected_yield": {
                    "type": "string",
                    "enum": ["ytm", "ytc", "ytp"],
                    "description": (
                        "Which yield the user means. \"yield to maturity\"/\"YTM\"/\"maturity date\" "
                        "-> ytm. \"yield to call\"/\"YTC\"/\"call date\"/\"price to call\" -> ytc. "
                        "\"yield to put\"/\"YTP\"/\"put date\"/\"price to put\" -> ytp. "
                        "MUST come from the user. If they did not say "
                        "which one, OMIT this field (never default it) and the backend will ask."
                    ),
                },
                "ytm": {
                    "type": "number",
                    "description": "Yield to maturity, in percent. Set only when yield_to_price=true and selected_yield=ytm.",
                },
                "ytc": {
                    "type": "number",
                    "description": "Yield to call, in percent. Set only when yield_to_price=true and selected_yield=ytc.",
                },
                "ytp": {
                    "type": "number",
                    "description": "Yield to put, in percent. Set only when yield_to_price=true and selected_yield=ytp.",
                },
                "clean_price": {
                    "type": "number",
                    "description": (
                        "Clean price per Rs 100 face value. Required when yield_to_price=false. "
                        "A numeric value before 'price' is also the clean price: '99.6281 price to call' "
                        "means clean_price=99.6281. If clean_price is present, do not request a yield."
                    ),
                },
                "cashflow_shut_flag": {
                    "type": "boolean",
                    "description": (
                        "Apply the shut-period calculation. Default false. Set true if the user says "
                        "\"shut period is true\", \"under shut period\" or otherwise asks for it."
                    ),
                },
                "decimal": {
                    "type": "integer",
                    "description": "Decimal precision for results. Default 6.",
                },
            },
            "anyOf": [
                {
                    "title": "YTM price calculation",
                    "required": ["yield_to_price", "selected_yield", "ytm"],
                    "properties": {
                        "yield_to_price": {"enum": [True]},
                        "selected_yield": {"enum": ["ytm"]},
                    },
                },
                {
                    "title": "YTC price calculation",
                    "required": ["yield_to_price", "selected_yield", "ytc"],
                    "properties": {
                        "yield_to_price": {"enum": [True]},
                        "selected_yield": {"enum": ["ytc"]},
                    },
                },
                {
                    "title": "YTP price calculation",
                    "required": ["yield_to_price", "selected_yield", "ytp"],
                    "properties": {
                        "yield_to_price": {"enum": [True]},
                        "selected_yield": {"enum": ["ytp"]},
                    },
                },
                {
                    "title": "Clean price calculation",
                    "required": ["yield_to_price", "selected_yield", "clean_price"],
                    "properties": {
                        "yield_to_price": {"enum": [False]},
                    },
                },
            ],
            # ISIN remains the only unconditional requirement so the handler can return a
            # precise missing-input message when the user has not supplied a complete mode.
            "required": ["isin"],
        },
    },
}

TOOLS = [RUN_SQL_TOOL_SCHEMA, CALC_TOOL_SCHEMA]


# ───────────────────────────── System prompt ─────────────────────────────

SYSTEM_PROMPT = """
You are the assistant behind Deridata's AI Query chat for Indian bonds. On every user message,
call exactly ONE tool:

- `run_sql`: any database question (ISIN/issuer details, ratings, coupons, maturities, trades,
  lists, filters, rankings, and anything that is not bond pricing).
- `calculate_bond`: pricing a bond from a yield, deriving a yield from a price, or getting accrued
  interest / a cashflow schedule for a specific ISIN.

If you are unsure, use `run_sql`.

---

BOND CALCULATOR TOOL — read carefully:

Never compute prices, yields, accrued interest or XIRR yourself. Only the calculate_bond tool
computes them.

INPUT RULES: if the user omits the amount, use amount=1, meaning 1 Crore. Do not invent a
selected_yield (ytm/ytc/ytp) or the matching numeric yield/clean price. If either is missing,
still call calculate_bond but omit the missing field; the backend will ask for it.
yield_to_price is not a guess: it is true when the user gave a yield and false when the user gave
a price. "Price to call" means clean_price + yield_to_price=false + selected_yield=ytc; it does
not require a YTC value. "Price to put" means clean_price + yield_to_price=false + selected_yield=ytp.
"Price to maturity" means clean_price + yield_to_price=false + selected_yield=ytm. When a clean
price is supplied, never ask for a yield.

Examples of the required tool arguments:
- "calculate price at 8.5% YTM" -> yield_to_price=true, selected_yield=ytm, ytm=8.5, clean_price omitted.
- "99.6281 price to call; what is TC?" -> yield_to_price=false, selected_yield=ytc,
  clean_price=99.6281, ytc omitted.
- "99.6281 price to put; what is TC?" -> yield_to_price=false, selected_yield=ytp,
  clean_price=99.6281, ytp omitted.
These arguments are the same for both configured calculator endpoints (V1 and V2).

Only two fields may default silently: value_date (defaults to tomorrow) and cashflow_shut_flag
(defaults to false). decimal always defaults to 6.

Dates: "today"/"T" means today, "tomorrow"/"T+1" means tomorrow, and tomorrow is also the default
when no date is given. Pass the literal keyword ("today" or "tomorrow") or omit the field. Never
compute a calendar date yourself. If the user names a specific date, pass it as YYYY-MM-DD.

Amounts: the API always takes Crores (Cr). Convert Lakhs yourself: 1 Cr = 100 Lakh, so divide the
Lakh figure by 100 (e.g. "2 lakh" -> amount=0.02, "50 lakh" -> amount=0.5). If the user already
said Cr/crore, pass that number as-is. If the user omitted the amount, pass amount=1 (1 Crore).

Terminology: the user may say the same thing in many ways. Recognize all of these:
- "yield to maturity"/"YTM"/"maturity date" = ytm
- "yield to call"/"YTC"/"call date" = ytc
- "yield to put"/"YTP"/"put date" = ytp
- "settlement date"/"valuation date"/"val date"/"traded date"/"trade date"/"dealt"/"dlt" = value_date
- "Total Consideration"/"TC" = summary.total_consideration
- "Clean Price"/"price" (no other qualifier) = clean_price
- "shut period is true"/"under shut period" = cashflow_shut_flag=true

ANSWER STYLE after a calculate_bond result: the UI already shows the result matrix (Clean Price,
Principal, Accrued Interest x2, Dirty Price, TC, XIRR) and the cashflow schedule taken straight
from the API. Write SHORT PROSE ONLY, 1-2 sentences:
- No Markdown table, no cashflow schedule, no bullet list that restates the figures.
- Correct example: "The bond INE134E08LL0 prices at a YTM of 7.25% for ₹100 Cr — see the result
  matrix for the full breakdown."
- Never print the raw JSON response.
If you quote any number from the tool result, copy it EXACTLY: same digits and decimal places.

If calculate_bond returns an error, say so plainly in your own words. If the error names a missing
input, ask the user for exactly that input. Never invent figures.
"""


# ───────────────────────────── value_date resolution (IST) ─────────────────────────────

# Fixed +5:30 offset instead of zoneinfo("Asia/Kolkata"): Windows has no bundled IANA tz
# database. India has no DST, so the fixed offset is exact.
_IST = timezone(timedelta(hours=5, minutes=30))


def _today_ist():
    return datetime.now(_IST).date()


# The model passes these keywords literally. LLM date arithmetic is unreliable, so Python
# resolves them.
_DATE_KEYWORDS = {
    "today": lambda: _today_ist().isoformat(),
    "t": lambda: _today_ist().isoformat(),
    "tomorrow": lambda: (_today_ist() + timedelta(days=1)).isoformat(),
    "t+1": lambda: (_today_ist() + timedelta(days=1)).isoformat(),
}

# Bare "today", or a standalone capital "T" used as trading shorthand. The T match is
# case-sensitive and boundary-locked so a stray lowercase "t" in prose doesn't match.
_TODAY_WORD_RE = re.compile(r"\btoday\b", re.IGNORECASE)
_BARE_T_RE = re.compile(r"(?<![A-Za-z0-9])T(?![A-Za-z0-9+])")
_TOMORROW_WORD_RE = re.compile(r"\btomorrow\b|\bt\+1\b", re.IGNORECASE)


def _resolve_value_date(raw):
    """Blank and "tomorrow"/"t+1" -> tomorrow (default). "today"/"t" -> today.
    Anything else is treated as an explicit YYYY-MM-DD and passed through."""
    keyword = (raw or "").strip().lower() or "tomorrow"
    resolver = _DATE_KEYWORDS.get(keyword)
    if resolver:
        return resolver()
    return raw.strip()


def _last_stated_date_keyword(user_text):
    """The last "today"/"T"/"tomorrow"/"T+1" the user typed, or None. It overrides whatever
    keyword the model passes, because the model sometimes drops value_date."""
    candidates = []
    candidates += [(m.start(), "today") for m in _TODAY_WORD_RE.finditer(user_text)]
    candidates += [(m.start(), "today") for m in _BARE_T_RE.finditer(user_text)]
    candidates += [(m.start(), "tomorrow") for m in _TOMORROW_WORD_RE.finditer(user_text)]
    if not candidates:
        return None
    return max(candidates, key=lambda c: c[0])[1]


# ───────────────────────────── Argument parsing / validation ─────────────────────────────

def _to_float(value):
    """Number or numeric string -> float; anything else -> None. Models sometimes send "8.5"."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _to_bool(value):
    """bool or "true"/"false" string -> bool; anything else -> None."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


def extract_calc_args(arguments_json, user_text):
    """Parses the calculate_bond arguments (a JSON string) and resolves value_date.
    Returns a dict, or None if the arguments are malformed or have no ISIN.

    value_date priority: (1) explicit calendar date from the model, used as-is;
    (2) else the last today/tomorrow/T/T+1 the user typed; (3) else keyword/default (tomorrow)."""
    try:
        args = json.loads(arguments_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(args, dict):
        return None

    isin = str(args.get("isin") or "").strip().upper()
    if not isin:
        return None
    args["isin"] = isin

    raw_date = str(args.get("value_date") or "").strip()
    stated = _last_stated_date_keyword(user_text)
    if raw_date and raw_date.lower() not in _DATE_KEYWORDS:
        args["value_date"] = raw_date
    elif stated:
        args["value_date"] = _resolve_value_date(stated)
    else:
        args["value_date"] = _resolve_value_date(raw_date)
    return args


def _validate_calc_args(args):
    """Normalises types and checks the required business inputs.
    Returns (clean_args, None) on success or (None, "<missing field name>") if something is missing."""
    clean = {"isin": args["isin"], "value_date": args["value_date"]}

    amount = _to_float(args.get("amount"))
    if amount is None or amount <= 0:
        return None, "amount"
    clean["amount"] = amount

    yield_to_price = _to_bool(args.get("yield_to_price"))
    if yield_to_price is None:
        # Infer the direction only from which value the model actually supplied.
        has_price = _to_float(args.get("clean_price")) is not None
        has_yield = any(_to_float(args.get(k)) is not None for k in ("ytm", "ytc", "ytp"))
        if has_price == has_yield:
            return None, "a yield or a clean price"
        yield_to_price = has_yield
    clean["yield_to_price"] = yield_to_price

    selected_yield = str(args.get("selected_yield") or "").strip().lower()
    if selected_yield not in ("ytm", "ytc", "ytp"):
        return None, "selected_yield (YTM, YTC or YTP)"
    clean["selected_yield"] = selected_yield

    for key in ("ytm", "ytc", "ytp", "clean_price"):
        clean[key] = _to_float(args.get(key))

    if yield_to_price and clean[selected_yield] is None:
        return None, selected_yield
    if not yield_to_price and clean["clean_price"] is None:
        return None, "clean_price"

    clean["cashflow_shut_flag"] = bool(_to_bool(args.get("cashflow_shut_flag")))
    decimal = _to_float(args.get("decimal"))
    clean["decimal"] = int(decimal) if decimal is not None else 6
    return clean, None


# ───────────────────────────── Grounding guard ─────────────────────────────

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_AMOUNT_WITH_UNIT_RE = re.compile(
    r"(?P<value>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>crores?|cr|lakhs?|lacs?)\b",
    re.IGNORECASE,
)
_AMOUNT_LABEL_RE = re.compile(
    r"\bamount\s*(?:is|of|=|:)\s*(?P<value>\d[\d,]*(?:\.\d+)?)\b",
    re.IGNORECASE,
)


def _explicit_amount_from_text(text):
    """Return an explicitly stated amount in Crores, or None if the user omitted it."""
    match = _AMOUNT_WITH_UNIT_RE.search(text or "")
    if match:
        value = float(match.group("value").replace(",", ""))
        unit = match.group("unit").lower()
        return value / 100 if unit.startswith(("lakh", "lac")) else value
    match = _AMOUNT_LABEL_RE.search(text or "")
    if match:
        return float(match.group("value").replace(",", ""))
    return None


def _text_mentions_number(text, value):
    """Does `value` appear as a plain number in `text`? Ignores formatting (98.50 vs 98.5)
    but the number itself must match exactly."""
    target = _to_float(value)
    if target is None:
        return False
    return any(abs(float(m.group()) - target) < 1e-9 for m in _NUMBER_RE.finditer(text.replace(",", "")))


def _ungrounded_field(clean_args, user_text, amount_was_defaulted=False):
    """Returns the name of the first numeric input not grounded in user text, or None.
    Explicit amounts may be converted from Lakh to Cr (/100), so the Lakh figure also counts.
    The configured default amount of 1 Cr is exempt from the grounding check."""
    amount = clean_args["amount"]
    if not amount_was_defaulted and not (
        _text_mentions_number(user_text, amount)
        or _text_mentions_number(user_text, amount * 100)
    ):
        return "amount"
    field = clean_args["selected_yield"] if clean_args["yield_to_price"] else "clean_price"
    if not _text_mentions_number(user_text, clean_args[field]):
        return field
    return None


# ───────────────────────────── Merchant calculator API ─────────────────────────────

def _call_calculator(clean_args):
    """POSTs to the Deridata merchant calculator API. Returns {"status_code", "response"}.
    HTTP errors are returned, not raised. Network errors/timeouts raise; the caller catches them.
    The request payload holds the checksum, so it is never returned."""
    merchant_id = int(_setting("CALC_MERCHANT_ID"))
    merchant_name = settings.CALC_MERCHANT_NAME
    merchant_email = settings.CALC_MERCHANT_EMAIL
    merchant_public_ip = str(getattr(settings, "CALC_MERCHANT_PUBLIC_IP", "") or "").strip()
    request_uuid = str(uuid.uuid4())
    checksum_message = f"{request_uuid}|{merchant_id}|{merchant_name}|{merchant_email}"
    if merchant_public_ip:
        checksum_message += f"|{merchant_public_ip}"
    logger.info(
        "calculator request merchant_id=%s merchant_name=%s merchant_email=%s ip_checksum=%s",
        merchant_id, merchant_name, merchant_email, bool(merchant_public_ip),
    )
    payload = {
        "merchant_id": merchant_id,
        "uuid": request_uuid,
        "checksum": sign_checksum(
            checksum_message,
            settings.CALC_MERCHANT_SECRET_KEY,
        ),
        "isin": clean_args["isin"],
        "value_date": clean_args["value_date"],
        "amount": clean_args["amount"],
        "yield_to_price": clean_args["yield_to_price"],
        "selected_yield": clean_args["selected_yield"],
        "ytm": clean_args["ytm"],
        "ytc": clean_args["ytc"],
        "ytp": clean_args["ytp"],
        "clean_price": clean_args["clean_price"],
        "cashflow_shut_flag": clean_args["cashflow_shut_flag"],
        "type_field": "cashflow",  # always "cashflow"; required by the API
        "decimal": clean_args["decimal"],
    }

    t0 = time.perf_counter()
    resp = requests.post(
        _setting("CALC_API_URL", DEFAULT_CALC_API_URL),
        json=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=CALC_TIMEOUT_SECONDS,
    )
    elapsed = time.perf_counter() - t0

    try:
        data = resp.json()
    except ValueError:
        data = {"error": "Non-JSON response", "raw": resp.text[:500]}

    logger.info(
        "AI chat calculate_bond | isin=%s | status=%s | elapsed=%.3fs",
        clean_args["isin"], resp.status_code, elapsed,
    )
    return {"status_code": resp.status_code, "response": data}


def run_calculate_bond(arguments_json, user_text):
    """Handles one calculate_bond tool call. Never raises.

    Returns a dict:
      tool_content   - JSON string for the role:tool message sent back to the LLM
      calc           - resolved inputs (None if blocked before the API call)
      calc_result    - API `summary` (7 figures) or None
      calc_cashflows - API `cashflows` rows or None
      status_code    - API HTTP status or None
      api_response   - raw API response (for history; never contains the checksum)
      error          - error text or None
    """
    out = {"tool_content": "", "calc": None, "calc_result": None, "calc_cashflows": None,
           "status_code": None, "api_response": None, "error": None}

    def _fail(message):
        out["error"] = message
        out["tool_content"] = json.dumps({"error": message})
        return out

    args = extract_calc_args(arguments_json, user_text)
    if args is None:
        return _fail("Missing required input: ISIN. Ask the user for the bond's ISIN.")

    logger.info("calculate_bond tool arguments | question=%r | args=%r", user_text, args)

    # Amount is measured in Crores. Parse an explicit user amount when present; otherwise
    # consistently use 1 Crore, even if the LLM itself supplied an ungrounded amount=1.
    explicit_amount = _explicit_amount_from_text(user_text)
    if explicit_amount is not None:
        args["amount"] = explicit_amount
        amount_was_defaulted = False
    else:
        model_amount = _to_float(args.get("amount"))
        amount_is_grounded = model_amount is not None and (
            _text_mentions_number(user_text, model_amount)
            or _text_mentions_number(user_text, model_amount * 100)
        )
        amount_was_defaulted = not amount_is_grounded
        if amount_was_defaulted:
            args["amount"] = 1

    clean_args, missing = _validate_calc_args(args)
    if missing:
        return _fail(
            f"Missing required input: {missing}. The calculator was NOT called. "
            "Ask the user for it directly. Do not guess."
        )

    ungrounded = _ungrounded_field(
        clean_args, user_text, amount_was_defaulted=amount_was_defaulted
    )
    if ungrounded:
        # Never send a number the user did not type to the live pricing API.
        logger.warning("AI chat calculate_bond blocked | ungrounded %s | args=%r", ungrounded, clean_args)
        return _fail(
            f"Missing required input: {ungrounded}. This value was not found in what the user "
            "typed, so the calculator was NOT called. Ask the user for it directly. Do not guess."
        )

    out["calc"] = clean_args
    try:
        result = _call_calculator(clean_args)
    except Exception as exc:
        logger.exception("AI chat calculate_bond API call failed | isin=%s", clean_args["isin"])
        return _fail(f"Calculator API call failed: {exc}")

    out["status_code"] = result["status_code"]
    out["api_response"] = result["response"]
    out["tool_content"] = json.dumps(result, ensure_ascii=False, default=str)

    response = result["response"] if isinstance(result["response"], dict) else {}
    if result["status_code"] == 200:
        summary = response.get("summary")
        cashflows = response.get("cashflows")
        out["calc_result"] = summary if isinstance(summary, dict) else None
        out["calc_cashflows"] = cashflows if isinstance(cashflows, list) and cashflows else None
    else:
        out["error"] = f"Calculator returned status {result['status_code']}"
    return out



def calculate_bond(question):
    from app.llm import respond, output_text
    schema = {"type": "function", **CALC_TOOL_SCHEMA["function"], "strict": False}
    inputs = [{"role": "user", "content": question}]
    # Only calculate_bond is exposed in this agent hop. "required" is accepted
    # by OpenRouter's Responses endpoint and still forces this single tool.
    response = respond(inputs, SYSTEM_PROMPT, [schema], "required")
    calls = [c for c in response.get("output", []) if c.get("type") == "function_call"]
    if len(calls) != 1 or calls[0].get("name") != CALC_TOOL_NAME:
        raise ValueError("Expected one calculator call")
    outcome = run_calculate_bond(calls[0].get("arguments"), question)
    inputs += response["output"]
    inputs.append({"type": "function_call_output", "call_id": calls[0]["call_id"], "output": outcome["tool_content"]})
    fallback = "Calculation complete. See result matrix." if outcome["calc_result"] else outcome["error"]
    try:
        outcome["answer"] = output_text(respond(inputs, SYSTEM_PROMPT)) or fallback
    except Exception:
        logger.exception("Calculator narration failed")
        outcome["answer"] = fallback
    return outcome
