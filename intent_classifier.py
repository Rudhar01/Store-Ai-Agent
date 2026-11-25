"""
Intent classifier for the Shopify AI agent.

Reads intent_schema.json (the single source of truth for supported intents,
actions, and entities) and uses it to build a system prompt for the LLM.
Every user message is classified into one intent AND one action of that
intent before the backend decides which Shopify action to run.

Schema shape (v1.1): each ACTION has its own description, required/optional
entities and example utterances, so similar actions (track_order vs
list_recent_orders, search_products vs get_recommendations, ...) can be told
apart. Older schemas that only define these at intent level still work.

Everything the model returns is treated as untrusted input: the action must
belong to the intent, entities are limited to the keys declared for that
action, and numbers / order numbers / policy types are normalised, so
downstream code (float(price_min), int(quantity), ...) can't crash on
"$50" or "#1042".
"""

import json
import re
from pathlib import Path

import llm_selector

import os

if (os.environ.get("LANGFUSE_PUBLIC_KEY") or "").strip() and (os.environ.get("LANGFUSE_SECRET_KEY") or "").strip():
    try:
        from langfuse import observe
    except ImportError:
        def observe(*args, **kwargs):
            def decorator(f):
                return f
            return decorator
else:
    def observe(*args, **kwargs):
        def decorator(f):
            return f
        return decorator

SCHEMA_PATH = Path(__file__).parent / "intent_schema.json"

# Qwen3-family models can emit a reasoning block before the answer when
# "thinking mode" is on. Strip it so it never breaks json parsing.
_THINK_RE = re.compile(r"<(?:think|thought)>.*?</(?:think|thought)>", re.DOTALL | re.IGNORECASE)

_MAX_EXAMPLES_PER_ACTION = 4

# Entity keys that must be numbers / have a fixed format.
_FLOAT_ENTITIES = ("price_min", "price_max")
_INT_ENTITIES = ("quantity",)
_ORDER_ENTITIES = ("order_number", "order_id")
_EMAIL_RE = re.compile(r"^[\w.+\-]+@[\w\-]+\.[\w.\-]+$")

ACTION_ACTIONS = {
    # cart mutations
    "add_item",
    "add_all_to_cart",
    "remove_item",
    "edit_quantity",
    "clear_cart",
    "swap_item",
    # checkout & payment
    "initiate_payment",
    "confirm_payment_otp",
    "save_payment_credentials",
    # order modification
    "cancel_order",
    "edit_address",
    "request_order_return",
    "return_order",
    # alerts & scheduled tasks
    "create_instruction",
    # claims & account
    "submit_claim",
    "register",
    "login",
    "logout",
    "forgot_password",
}

CONVERSATIONAL_ACTIONS = {
    "search_products",
    "check_availability",
    "get_recommendations",
    "recommend_products",
    "assistant_help",
    "answer_policy_question",
    "track_order",
    "list_recent_orders",
    "get_my_orders",
    "view_cart",
    "nudge_abandoned_cart",
    "check_claim_status",
    "list_my_alerts",
    "check_return_eligibility",
    "clarify",
}


def determine_message_type(intent: str, action: str, user_message: str = "") -> str:
    """Classifies user message as either 'action' or 'normal' (conversational).
    - 'action': User commands a state mutation (add/remove from cart, checkout, cancel, update address, subscribe alert, initiate return).
    - 'normal': User is chatting, asking questions, checking product availability, checking return eligibility, browsing, or asking policies."""
    msg_low = str(user_message or "").strip().lower()

    # Product availability & return eligibility questions are always normal conversational messages
    if action in ("check_availability", "check_return_eligibility") or any(w in msg_low for w in [
        "available or not", "whether this product is available", "is it available", "in stock", "is this available",
        "can i return", "whether i can return", "eligible for return", "is my order returnable", "return policy for",
        "check return", "return eligibility"
    ]):
        return "normal"

    if action in ("request_order_return", "return_order"):
        return "action"

    if action in ACTION_ACTIONS:
        return "action"
    if action in CONVERSATIONAL_ACTIONS:
        return "normal"

    if action == "subscribe_restock":
        if any(w in msg_low for w in ["notify me", "alert me", "email me when", "tell me when back", "subscribe"]):
            return "action"
        return "normal"

    if intent in ("cart_management", "payment_checkout", "order_management"):
        return "action"
    return "normal"


def is_action_message(intent: str, action: str, user_message: str = "") -> bool:
    """Returns True if the message represents an executable action, False if conversational/normal."""
    return determine_message_type(intent, action, user_message) == "action"


def _strip_thinking(text: str) -> str:
    if not text:
        return ""
    return _THINK_RE.sub("", text).strip()


def load_schema() -> dict:
    with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------
def _action_fields(intent: dict, action: dict) -> tuple[list, list, list]:
    """(required, optional, examples) for an action. Falls back to the
    intent-level lists when the schema is the older, intent-level shape."""
    def pick(key):
        return action[key] if key in action else intent.get(key, [])
    return pick("required_entities"), pick("optional_entities"), pick("example_utterances")


def build_system_prompt(schema: dict) -> str:
    """Turn the schema into a system prompt: every intent, and under it every
    action with its own description, entities and example phrasing."""
    lines = [
        "You are an intent classifier for a Shopify shopping assistant.",
        "Classify the user's message into exactly one intent and exactly one action of that intent.",
        "Pick the action whose description fits best; descriptions say when NOT to use an action.",
        "Judge by MEANING, not exact wording: shoppers use slang, typos, short or indirect phrasing, and may mix languages (for example Hinglish). Pick the closest action even when the wording differs from every example.",
        "Engage the shopper: Every user message in an online store reflects an intent to browse, buy, track, or ask. Greetings, store questions, and 'what can you do' map to 'general_chat.assistant_help'. Interest in any product, category, or 'tell me about X' maps to 'product_search.search_products'. Questions checking if an item is available or in stock map to 'product_search.check_availability'. Recommendation requests map to 'general_chat.recommend_products' or 'product_search.get_recommendations'.",
        "Determine the message_type: Flag 'action' (is_action=true) ONLY when the user explicitly commands a state mutation (add/remove from cart, checkout, cancel order, update address, subscribe alert, initiate return). Flag 'normal' (is_action=false) for conversational inquiries, checking product availability, checking return eligibility or policy, browsing products, asking policies, chatting, or asking general questions.",
        "Use 'fallback.clarify' whenever the message is ambiguous, unclear, or does not map confidently to any intent — do not guess. Reserve it for both uninterpretable gibberish AND short vague messages that could mean many things.",
        "If a 'Recent conversation' block is given, use it only to resolve references such as 'that one' or 'the second one'; classify ONLY the latest message.",
        "",
        "Supported intents and actions:",
    ]

    for intent in schema["intents"]:
        lines.append(f"- {intent['name']}: {intent['description']}")
        per_action = any(("example_utterances" in a or "required_entities" in a) for a in intent["actions"])

        for action in intent["actions"]:
            desc = action.get("description")
            lines.append(f"    * {action['name']}" + (f": {desc}" if desc else ""))
            if per_action:
                req, opt, examples = _action_fields(intent, action)
                if req:
                    lines.append(f"        required entities: {', '.join(req)}")
                if opt:
                    lines.append(f"        optional entities: {', '.join(opt)}")
                if examples:
                    lines.append("        examples: " + " | ".join(f'"{e}"' for e in examples[:_MAX_EXAMPLES_PER_ACTION]))

        if not per_action:  # legacy schema: entities / examples only exist per intent
            ents = ", ".join(intent.get("required_entities", []) + intent.get("optional_entities", []))
            examples = " | ".join(intent.get("example_utterances", [])[:3])
            if ents:
                lines.append(f"    entities to extract if present: {ents}")
            if examples:
                lines.append(f"    example phrasings: {examples}")

        if intent.get("policy_types"):
            lines.append(f"    policy_type must be exactly one of: {', '.join(intent['policy_types'])}")

    lines += [
        "",
        "Entity rules:",
        "- Only use entity keys listed for the action you chose. Omit anything the user didn't say; never invent values.",
        "- Keep text entities (product names, colors, issue descriptions) in the language the user wrote them in.",
        "- order_number: digits only, without '#'. price_min, price_max, quantity: plain numbers, no currency symbols.",
        "- For product names and search terms, return the shopper's words with obvious typos fixed (for example 'tshirt' -> 't-shirt').",
        "",
        "Always detect the language the user wrote or spoke in, and return its ISO 639-1 code as 'language' — even if it's not English. Do not translate the user's message; only report what language it's in.",
        "",
        "Respond ONLY with a JSON object in this exact shape, no other text:",
        json.dumps(schema["classification_output_format"], indent=2),
    ]
    return "\n".join(lines)


# The prompt only depends on the schema, so build it once per schema object.
# (The schema is stored alongside the prompt so its id() can't be reused.)
_PROMPT_CACHE: dict[int, tuple[dict, str]] = {}


def _system_prompt(schema: dict) -> str:
    cached = _PROMPT_CACHE.get(id(schema))
    if cached is None:
        cached = (schema, build_system_prompt(schema))
        _PROMPT_CACHE[id(schema)] = cached
    return cached[1]


# ---------------------------------------------------------------------
# Lookup + normalising the model's (untrusted) output
# ---------------------------------------------------------------------
def _find_intent(schema: dict, intent_name: str) -> dict | None:
    return next((i for i in schema["intents"] if i["name"] == intent_name), None)


def _find_action(schema: dict, intent_name: str, action_name: str) -> dict | None:
    intent = _find_intent(schema, intent_name)
    if not intent:
        return None
    return next((a for a in intent["actions"] if a["name"] == action_name), None)


def _parse_json(raw: str) -> dict | None:
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r"\{.*\}", raw or "", re.DOTALL)  # JSON wrapped in prose / code fences
        if not m:
            return None
        try:
            parsed = json.loads(m.group())
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def _confidence(value) -> float:
    try:
        c = float(value)
    except (TypeError, ValueError):
        return 0.0
    if 1 < c <= 100:  # model answered with a percentage
        c /= 100
    return max(0.0, min(1.0, c))


def _language(value) -> str:
    lang = str(value or "en").strip().lower().replace("_", "-").split("-")[0]
    return lang if re.fullmatch(r"[a-z]{2,3}", lang) else "en"


def _to_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", str(value))  # 1,299 -> 1299
    m = re.search(r"\d+(?:\.\d+)?", text)
    return float(m.group()) if m else None


def _normalise_policy(value, allowed: list[str]) -> str | None:
    if not allowed:
        return str(value)
    key = re.sub(r"[\s\-]+", "_", str(value).strip().lower())
    if key in allowed:
        return key
    for candidate in allowed:  # "refund" / "returns" -> refund_policy
        if key and (key in candidate or candidate.replace("_policy", "") in key):
            return candidate
    return None


def _clean_entities(raw, intent: dict, action: dict) -> dict:
    if not isinstance(raw, dict):
        return {}
    req, opt, _ = _action_fields(intent, action)
    allowed = set(req) | set(opt)
    out = {}
    for key, value in raw.items():
        if key not in allowed or value in (None, "", [], {}):
            continue
        if key in _FLOAT_ENTITIES:
            value = _to_number(value)
        elif key in _INT_ENTITIES:
            n = _to_number(value)
            value = max(1, int(n)) if n is not None else None
        elif key in _ORDER_ENTITIES:
            digits = re.sub(r"\D", "", str(value))
            value = digits or None
        elif key == "email":
            value = str(value).strip().lower()
            value = value if _EMAIL_RE.match(value) else None
        elif key == "policy_type":
            value = _normalise_policy(value, intent.get("policy_types", []))
        elif key == "otp_code":
            digits = re.sub(r"\D", "", str(value))
            value = digits if len(digits) >= 4 else str(value).strip()
        elif key == "card_number":
            digits = re.sub(r"\D", "", str(value))
            value = digits if len(digits) >= 12 else str(value).strip()
        elif key in ("query", "product_name_or_id"):
            val_str = str(value).strip()
            val_cleaned = re.sub(
                r"^(?:tell\s+me\s+about\s+(?:some\s+|a\s+|an\s+|the\s+)?|do\s+you\s+have\s+(?:any\s+|some\s+)?|show\s+me\s+(?:some\s+|a\s+|an\s+|the\s+)?|find\s+me\s+|search\s+for\s+|looking\s+for\s+)",
                "",
                val_str,
                flags=re.IGNORECASE,
            ).strip()
            qty_match = re.match(
                r"^(\d+)\s*(?:x\b|units?\b|pieces?\b|items?\b|pcs?\b|qty\b|quantity\b)?(?:\s+of\b)?\s+(.+)$",
                val_cleaned,
                re.IGNORECASE,
            )
            if qty_match and "quantity" in allowed and not out.get("quantity") and not raw.get("quantity"):
                try:
                    num = int(qty_match.group(1))
                    if num > 0:
                        out["quantity"] = num
                        val_cleaned = qty_match.group(2).strip()
                except (ValueError, TypeError):
                    pass
            value = val_cleaned or val_str
        if value is None:
            continue
        out[key] = value
    return out


def _is_availability_inquiry(msg_low: str) -> bool:
    if any(k in msg_low for k in ["notify", "alert", "email me", "remind me"]):
        return False
    return (
        "available" in msg_low
        or "in stock" in msg_low
        or "out of stock" in msg_low
        or any(w in msg_low for w in ["check availability", "whether this product is available", "is it available"])
    )


def _extract_availability_product(user_message: str) -> str:
    clean_p = re.sub(
        r"\b(tell me whether|tell me if|is it|is this|are these|whether this|check availability|available or not|in stock|out of stock|available in stock|is|are|available|product|this item|this|it|that|the|do you have|got)\b",
        "",
        user_message,
        flags=re.IGNORECASE,
    ).strip("?.,! ")
    if clean_p.lower() in ("this", "it", "that", "item", "product", ""):
        return ""
    return clean_p


def _extract_order_number(text: str) -> str | None:
    m = re.search(r"#?\s*(\d{3,8})\b", text)
    return m.group(1) if m else None


def _is_return_inquiry(msg_low: str) -> bool:
    return any(p in msg_low for p in [
        "can i return", "whether i can return", "eligible for return", "is my order returnable",
        "return policy for", "check return", "return eligibility", "returnable or not", "can we return",
        "allowed to return", "am i allowed to return", "possible to return"
    ]) or ("return" in msg_low and any(w in msg_low for w in ["whether", "can i", "if i can", "possible", "policy", "allowed", "eligible", "or not"]))


def _is_return_request(msg_low: str) -> bool:
    if _is_return_inquiry(msg_low):
        return False
    return any(p in msg_low for p in [
        "return my order", "return order", "start return", "initiate return", "request return",
        "submit return", "want to return", "please return", "process return", "mujhe return karna hai"
    ])


_MY_ORDERS_RE = re.compile(
    r"\b(my|all|past|previous|recent|active|current|pending|open)\b[^.?!]{0,30}\borders\b"
    r"|\blist of (my |the )?orders\b"
    r"|\border (history|list)\b"
    r"|\bwhat (have|did) i (order|ordered|bought|purchased)\b"
    r"|\b(show|list|see|view|track|where are|check|what are) (me )?(my |the |all )?orders\b"
    r"|\bmere saare orders dikhao\b|\bmere orders\b",
    re.IGNORECASE,
)


def _is_my_orders_query(msg_low: str) -> bool:
    return bool(_MY_ORDERS_RE.search(msg_low))


def _is_active_orders_query(msg_low: str) -> bool:
    if not any(k in msg_low for k in ["active", "pending", "open", "in progress"]):
        return False
    return any(p in msg_low for p in [
        "active order", "active orders", "orders in progress", "pending order", "pending orders",
        "open order", "open orders", "in progress orders"
    ]) or _is_my_orders_query(msg_low)


def _is_cancel_order_query(msg_low: str) -> bool:
    return any(p in msg_low for p in [
        "cancel order", "cancel my order", "want to cancel", "cancel #", "please cancel"
    ])


def _is_add_to_cart_query(msg_low: str) -> bool:
    if any(q in msg_low for q in ["how to", "how do i", "can i add", "what did i add", "when will", "why"]):
        return False
    has_cart_kw = bool(re.search(r"\b(cart|bag|basket)\b", msg_low))
    starts_add = bool(re.match(r"^(?:can you\s+)?(?:could you\s+)?(?:please\s+)?(?:add|put|place|insert)\s+", msg_low))
    if not (has_cart_kw or starts_add):
        return False
    return bool(re.search(r"\b(add|put|place|insert|buy)\b", msg_low))


_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_WORD_NUM_RE = re.compile(
    r"^\s*(?:qty|quantity\s*(?:of)?\s*)?(one|two|three|four|five|six|seven|eight|nine|ten)\s+"
    r"(?:(?:units?|pieces?|pcs?|items?|qty|quantity|nos?|copies|pairs?)\s+(?:of\s+)?|of\s+)?(.+)$",
    re.IGNORECASE,
)
_CART_ADD_LEAD_IN = re.compile(
    r"^(?:(?:hi|hello|hey)[,\s]+)?(?:i\s+(?:want|would\s+like|'d\s+like)\s+to\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|will\s+you\s+|please\s+)*"
    r"(?:add\s+(?:to|in|into)\s+(?:my\s+|the\s+)?(?:cart|bag|basket)|add|put|place|insert|buy|get)\s+",
    re.IGNORECASE,
)
_CART_ADD_TRAILING = re.compile(
    r"(?:\s+(?:(?:to|in|into|for)\s+(?:my\s+|the\s+)?(?:cart|bag|basket)|(?:to|in|into|for)\s+(?:cart|bag|basket)|(?:my|the)\s+(?:cart|bag|basket)|cart))?(?:[\s.,!?]+(?:please|for\s+me|right\s+now|now|thanks?|thank\s+you))*[\s.,!?]*$",
    re.IGNORECASE,
)
_CART_REMOVE_LEAD_IN = re.compile(
    r"^(?:(?:hi|hello|hey)[,\s]+)?(?:i\s+(?:want|would\s+like|'d\s+like)\s+to\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|will\s+you\s+|please\s+)*"
    r"(?:remove|delete|take\s+out|take\s+off|take|drop|discard|reduce(?:\s+(?:the\s+)?(?:quantity|qty)\s+of)?|decrease(?:\s+(?:the\s+)?(?:quantity|qty)\s+of)?)\s+",
    re.IGNORECASE,
)
_CART_REMOVE_TRAILING = re.compile(
    r"(?:\s+(?:(?:from|out\s+of|off|out|in)\s+(?:my\s+|the\s+)?(?:cart|bag|basket)|(?:from|out\s+of|off|out|in)\s+(?:cart|bag|basket)|(?:my|the)\s+(?:cart|bag|basket)|cart))?(?:[\s.,!?]+(?:please|for\s+me|right\s+now|now|thanks?|thank\s+you))*[\s.,!?]*$",
    re.IGNORECASE,
)
_SEARCH_LEAD_IN_PATTERN = re.compile(
    r"^(?:can you\s+)?(?:could you\s+)?(?:please\s+)?(?:show\s+me|find(?:\s+me)?|search(?:\s+for)?|look(?:\s+up|\s+for)?|"
    r"get(?:\s+me)?|i want(?:\s+to\s+see)?|i'm looking for|i am looking for|do you have(?:\s+any|\s+some)?|"
    r"tell me about(?:\s+any|\s+some)?|are there(?:\s+any)?|browse|where can i find|what(?:'s|\s+is) your cheapest)\s+",
    re.IGNORECASE,
)
_SEARCH_FILLER_PATTERN = re.compile(r"\b(products?|items?|please|for me|any|around|got|add|remove|delete|to my cart|from my cart|my cart|cart|some|few|available|your|the|best|all)\b", re.IGNORECASE)


def parse_cart_product_and_qty(
    user_message: str,
    *,
    is_remove: bool = False,
    default_qty: int | None = None,
) -> tuple[str, int | None]:
    """Extracts (clean_product_name, quantity) uniformly for cart add/remove messages."""
    msg = (user_message or "").strip()
    msg_low = msg.lower()
    qty = default_qty
    lead_re = _CART_REMOVE_LEAD_IN if is_remove else _CART_ADD_LEAD_IN
    trail_re = _CART_REMOVE_TRAILING if is_remove else _CART_ADD_TRAILING

    cleaned = lead_re.sub("", msg)
    cleaned = trail_re.sub("", cleaned).strip(" .,!?")
    # Run trailing strip twice in case "from my cart please" / "to my cart now" left a fragment
    cleaned = trail_re.sub("", cleaned).strip(" .,!?")

    # Numeric variant/item ID references (e.g. "variant 201", "item 201")
    m_var = re.search(r"\b(?:variant(?:\s*id)?|item(?:\s*id)?|id|product(?:\s*id)?)\s*#?\s*(\d{2,15})\b", cleaned, re.IGNORECASE)
    if m_var:
        var_id = m_var.group(1)
        m_q = re.search(r"\b(\d+)\s*(?:x\b|units?|pieces?|pcs?|items?|qty|quantity)?(?:\s+of\b)?\s+(?:variant|item|id)", cleaned, re.IGNORECASE)
        if m_q:
            qty = int(m_q.group(1))
        return var_id, qty

    if cleaned.isdigit():
        if len(cleaned) <= 2:
            return "", int(cleaned)
        return cleaned, default_qty

    # 1. Leading digit quantity: e.g. "2 units of Silence T-Shirt", "1 qty of Hoodie", "2x Beanie"
    m_lead_qty = re.match(
        r"^\s*(?:(?:qty|quantity)\s*(?:of\s+)?)?(\d+)(?!\d|\s*%|\.\d)\s*(?:x\b|(?:units?|pieces?|pcs?|items?|qty|quantity|nos?|copies|pairs?)\b)?(?:\s+of\b)?\s*(.*)$",
        cleaned,
        re.IGNORECASE,
    )
    if m_lead_qty:
        parsed_q = int(m_lead_qty.group(1))
        rest = (m_lead_qty.group(2) or "").strip()
        if rest or is_remove:
            qty = parsed_q
            cleaned = rest
    else:
        # 2. Leading word number after verb: e.g. "one unit of Silence T-Shirt", "two hoodies"
        m_word_num = _WORD_NUM_RE.match(cleaned)
        if m_word_num:
            qty = _WORD_NUMBERS[m_word_num.group(1).lower()]
            cleaned = m_word_num.group(2).strip()
        else:
            # 3. Trailing quantity with unit or explicit separator: e.g. "Silence T-Shirt 2 units", "Silence T-Shirt by 1", "Silence T-Shirt (2)", "Silence T-Shirt x2"
            m_trail_qty = re.match(
                r"^(.+?)\s+(?:by\s+|qty\s+|quantity\s+|\(\s*)?(\d+)(?!\d|\s*%)\s*(?:x\b|units?|pieces?|pcs?|items?|qty|quantity)\s*\)?\s*$",
                cleaned,
                re.IGNORECASE,
            ) or re.match(
                r"^(.+?)\s+(?:by|x|qty|quantity)\s*(\d+)(?!\d|\s*%)\s*$",
                cleaned,
                re.IGNORECASE,
            )
            if m_trail_qty:
                qty = int(m_trail_qty.group(2))
                cleaned = m_trail_qty.group(1).strip()
            else:
                # 4. Verb + digit fallback on raw message
                verb_pat = r"(?:remove|delete|take\s+out|take\s+off|take|drop|reduce|decrease)" if is_remove else r"(?:add|put|place|buy|get)"
                m_verb_qty = re.search(
                    r"^(?:can you\s+)?(?:could you\s+)?(?:please\s+)?" + verb_pat + r"\s+(\d+)(?!\d|\s*%|\.\d)\s*(?:units?|pieces?|pcs?|items?|qty|quantity)?(?:\s+of\b)?\s+(.+)$",
                    msg_low,
                )
                if m_verb_qty:
                    qty = int(m_verb_qty.group(1))
                    cleaned = trail_re.sub("", m_verb_qty.group(2)).strip()
                else:
                    # 5. Embedded quantity (e.g. "a slience 1 tshirt", avoiding percentages like "100%")
                    m_mid_qty = re.search(
                        r"\b(\d{1,2})(?!\d|\s*%|\.\d)\s*(?:x\b|units?\b|pieces?\b|pcs?\b|items?\b|qty\b|quantity\b)?(?:\s+of\b)?",
                        cleaned,
                        re.IGNORECASE,
                    )
                    if m_mid_qty:
                        qty = int(m_mid_qty.group(1))
                        cleaned = re.sub(
                            r"\b" + re.escape(m_mid_qty.group(1)) + r"(?!\d|\s*%|\.\d)\s*(?:x\b|units?\b|pieces?\b|pcs?\b|items?\b|qty\b|quantity\b)?(?:\s+of\b)?",
                            "",
                            cleaned,
                            count=1,
                            flags=re.IGNORECASE,
                        ).strip()

    cleaned = re.sub(r"^\s*(?:of|from|a|an|the|my)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\s*(?:a|an|the|my)\s+", "", cleaned, flags=re.IGNORECASE).strip(" .,!?")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # Reject conversational pronouns or bare cart nouns so callers don't search catalog for "it" or "cart"
    if cleaned.lower() in (
        "", "to cart", "cart", "from cart", "from my cart", "from", "bag", "basket",
        "it", "this", "that", "these", "those", "them", "to", "one",
        "item", "items", "unit", "units", "piece", "pieces",
        "the item", "product", "the product", "this product",
        "in cart", "into cart", "it please", "this please", "of it", "of this",
    ):
        cleaned = ""

    return cleaned, qty


def _is_remove_from_cart_query(msg_low: str) -> bool:
    if any(q in msg_low for q in ["how to", "how do i", "can i remove", "why"]):
        return False
    if not re.search(r"\b(remove|delete|take\s+out|take\s+off|take|drop|discard|reduce|decrease)\b", msg_low):
        return False
    if re.search(r"\b(reduce|decrease)\b", msg_low) and not re.search(r"\b(cart|bag|basket|quantity|qty|unit|units|item|by\s+\d+)\b", msg_low):
        return False
    has_cart_kw = bool(re.search(r"\b(cart|bag|basket)\b", msg_low))
    starts_remove = bool(_CART_REMOVE_LEAD_IN.match(msg_low))
    return has_cart_kw or starts_remove


def _extract_remove_cart_product_and_qty(user_message: str) -> tuple[str, int | None]:
    return parse_cart_product_and_qty(user_message, is_remove=True, default_qty=None)


def _is_clear_cart_query(msg_low: str) -> bool:
    if any(q in msg_low for q in ["how to", "how do i", "why"]):
        return False
    return bool(re.search(r"\b(clear|empty|reset)\s+(?:all\s+items\s+in\s+)?(?:my\s+|the\s+)?(?:cart|bag|basket)\b", msg_low)) or msg_low in {
        "clear cart", "clear my cart", "empty cart", "empty my cart", "delete cart", "delete my cart", "reset cart", "remove all from cart"
    }


_EXACT_GREETINGS = {
    "hi", "hello", "hey", "good morning", "good afternoon", "good evening",
    "hey there", "hi there", "hello there", "namaste", "hola", "sup", "howdy",
}
_CHECKOUT_RE = re.compile(
    r"\b(check ?out|perform checkout|checkout for me|place (my|the|an?) order|buy (it )?now|purchase now|pay now|proceed to checkout|go to checkout|take me to checkout|proceed to payment|complete checkout|pay for (my )?cart)\b",
    re.IGNORECASE,
)
_EXACT_CHECKOUT = {
    "checkout", "pay now", "proceed to checkout", "go to checkout",
    "pay for my cart", "complete checkout", "take me to checkout",
    "proceed to payment", "complete payment", "pay for cart",
}
_VIEW_CART_RE = re.compile(
    r"\b(view (my )?cart|show (me )?(my )?cart|what('s| is) in my cart|check (my )?cart|cart (items?|contents?)|my cart contains?|what do i have in my cart|see (my )?cart|open cart|show my bag|view bag)\b",
    re.IGNORECASE,
)
_EXACT_CART_VIEW = {
    "view cart", "show cart", "view my cart", "show my cart", "my cart",
    "what's in my cart", "whats in my cart", "see my cart", "check my cart",
}


def _is_greeting(msg_low: str) -> bool:
    clean = msg_low.strip(" .,!?")
    if clean in _EXACT_GREETINGS:
        return True
    return bool(re.match(r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening))\b", clean))


def _is_assistant_help(msg_low: str) -> bool:
    clean = msg_low.strip(" .,!?")
    if clean in {"help", "features", "who are you", "what can you do"}:
        return True
    return any(p in clean for p in [
        "who are you", "what can you do", "help me", "what are your features",
        "how can you help", "what do you do", "tell me what you can do",
        "what can i ask", "how does this work",
    ])


_STORE_OVERVIEW_RE = re.compile(
    r"^(?:(?:can|could|would)\s+you\s+(?:please\s+)?(?:tell|show|explain)\s+(?:me\s+)?)?"
    r"(?:"
    r"what\s+(?:types?|kinds?|sorts?|categories|variety|range|all)?\s*(?:of\s+)?(?:products?|items?|things?|stuff|categories|merchandise|stock)\s+"
    r"(?:do\s+you\s+|does\s+(?:the|this|your)\s+store\s+|you\s+)?(?:have|sell|offer|carry|stock)"
    r"|what\s+(?:all\s+)?(?:do\s+you\s+|does\s+(?:the|this|your)\s+store\s+)(?:sell|offer|carry|have|stock)"
    r"|what\s+(?:kind|type|sort)\s+of\s+(?:store|shop|brand|website)\s+is\s+(?:this|it)"
    r"|tell\s+me\s+(?:a\s+bit\s+|more\s+)?about\s+(?:your|the|this)\s+(?:store|shop|brand|company|catalog|collection|products?|items?)"
    r"|what\s+is\s+(?:this|your)\s+(?:store|shop)\s*(?:all\s+about)?"
    r")[\s?!.]*$",
    re.IGNORECASE,
)

_CASUAL_CHAT_EXACT = {
    "thank you", "thanks", "thanks a lot", "thank you so much", "many thanks", "appreciate it", "thx",
    "bye", "goodbye", "see you", "see you later", "talk to you later", "have a great day", "good night", "take care",
    "how are you", "how are u", "how r you", "how's it going", "hows it going", "what's up", "whats up",
    "how do you do", "how is it going", "how's your day", "nice to meet you",
    "are you a bot", "are you human", "are you real", "are you an ai", "are you ai",
    "who made you", "who created you", "what is your name", "what's your name",
    "ok", "okay", "alright", "cool", "great", "awesome", "nice", "perfect", "got it", "understood",
    "sounds good", "sure", "yes", "no", "nope", "maybe", "hmm", "never mind", "nevermind",
    "sorry", "my bad", "no problem", "np", "you're welcome", "welcome", "test", "testing",
    "i'm just browsing", "im just browsing", "just browsing", "just looking", "nothing much",
    "i have a question", "can i ask a question", "can i ask something", "can we talk", "talk to me",
}

_CONVERSATIONAL_Q_WORDS = {
    "what", "which", "who", "whom", "whose", "where", "when", "why", "how",
    "is", "are", "am", "was", "were", "do", "does", "did",
    "can", "could", "would", "should", "will", "have", "has", "may", "might",
}
_CONVERSATIONAL_PRONOUNS = {
    "you", "your", "you're", "youre", "yourself", "i'm", "im", "i've", "we", "us", "me",
    "bot", "ai", "human", "assistant", "agent", "store", "shop", "website", "company", "brand",
    "joke", "question", "language", "hindi", "english", "browsing", "chat", "talk", "speak",
    "thanks", "thank", "sorry", "hello", "hi", "hey", "bye", "ok", "okay", "sure", "yes", "no",
    "good", "cool", "great", "nice", "awesome", "helpful",
}


def _is_store_overview_query(msg_low: str) -> bool:
    clean = (msg_low or "").strip(" .,!?")
    if not clean:
        return False
    # Never catch queries with price constraints (those are catalog/budget searches like "what products under 800")
    if re.search(r"\b(under|below|less\s+than|above|over|between|cheapest)\b", clean):
        return False
    return bool(_STORE_OVERVIEW_RE.match(clean))


def _is_conversational_chitchat(msg_low: str) -> bool:
    clean = (msg_low or "").strip(" .,!?")
    if not clean:
        return False
    if clean in _CASUAL_CHAT_EXACT or clean in _EXACT_GREETINGS:
        return True
    if any(p in clean for p in [
        "thank you", "thanks a lot", "thank you so much", "appreciate it",
        "how are you", "how's it going", "what's up", "how do you do",
        "are you a bot", "are you an ai", "are you human", "are you real",
        "who created you", "who made you", "what is your name", "what's your name",
        "goodbye", "see you later", "talk to you later", "have a great day",
        "just browsing", "just looking", "have a question", "can i ask",
        "tell me a joke", "speak hindi", "speak english",
    ]):
        return True
    return False


def is_safe_conversational_message(msg_low: str) -> bool:
    """True when a short/general phrase is conversational rather than a literal product query."""
    clean = (msg_low or "").strip(" .,!?")
    if not clean:
        return False
    if _is_store_overview_query(clean) or _is_conversational_chitchat(clean) or _is_greeting(clean) or _is_assistant_help(clean):
        return True
    words = re.findall(r"[a-z']+", clean)
    if not words:
        return False
    if words[0] in _CONVERSATIONAL_Q_WORDS or (set(words) & _CONVERSATIONAL_PRONOUNS):
        return True
    return False


def _is_view_cart_query(msg_low: str) -> bool:
    clean = msg_low.strip(" .,!?")
    if clean in _EXACT_CART_VIEW or clean in {"cart", "my bag", "the cart"}:
        return True
    return bool(_VIEW_CART_RE.search(clean))


def _is_checkout_query(msg_low: str) -> bool:
    clean = msg_low.strip(" .,!?")
    if any(q in clean for q in ["can i pay with", "do you accept", "is cod", "is upi", "payment method", "how can i pay"]):
        return False
    if clean in _EXACT_CHECKOUT:
        return True
    return bool(_CHECKOUT_RE.search(clean))


def _is_policy_query(msg_low: str) -> tuple[bool, str]:
    clean = (msg_low or "").strip(" .,!?")
    if any(k in clean for k in ["upi", "cod", "cash on delivery", "payment method", "payment methods", "payment option", "can i pay with", "do you accept", "how can i pay"]):
        return True, "payment_policy"
    if any(k in clean for k in ["shipping policy", "delivery policy", "shipping charge", "delivery time", "how long does delivery take", "how long to deliver", "when will i receive my delivery", "do you ship to", "courier partner"]):
        return True, "shipping_policy"
    if any(k in clean for k in ["return policy", "refund policy", "how to return", "days to return", "what is your return policy", "what is your refund policy", "policy on returns", "policy on refunds"]):
        return True, "return_policy"
    if any(k in clean for k in ["warranty policy", "warranty coverage", "warranty period", "do you offer warranty", "how to claim warranty", "guarantee"]):
        return True, "warranty_policy"
    if any(k in clean for k in ["privacy policy", "data privacy", "how do you use my data", "privacy"]):
        return True, "privacy_policy"
    return False, ""


def _is_track_order_query(msg_low: str) -> tuple[bool, str | None]:
    if any(q in msg_low for q in ["return", "cancel", "change address", "eligible", "policy"]):
        return False, None
    m_cont = re.search(
        r"\b(?:what(?:'s|\s+is|\s+are)\s+(?:in|inside|(?:the\s+)?(?:contents?|items?|products?)\s+(?:of|in|inside))|"
        r"(?:the\s+)?contents?\s+of|items?\s+(?:in|inside|of)|"
        r"what\s+did\s+i\s+(?:order|buy|purchase|get)\s+in|"
        r"show\s+(?:me\s+)?(?:the\s+)?(?:contents?|items?|products?)\s+(?:of|in|inside))\s+(?:my\s+)?order\s*(?:#?\s*(\d{3,8}))?\b",
        msg_low,
        re.IGNORECASE,
    )
    if m_cont:
        ord_no = m_cont.group(1) or _extract_order_number(msg_low)
        return True, ord_no
    if any(p in msg_low for p in [
        "what is in my order", "what's in my order", "what is in order", "what's in order",
        "what is inside my order", "what is inside order", "contents of order", "contents of my order",
        "items in my order", "items in order", "what did i buy in order", "what did i order in",
        "show items in order", "show me items in order", "products in order"
    ]):
        return True, _extract_order_number(msg_low)
    m = re.search(r"\b(?:track|where is|status of|where's|check status of)\s+(?:my\s+)?(?:order|package|shipment)\s*(?:#?\s*(\d{3,8}))?\b", msg_low, re.IGNORECASE)
    if m:
        ord_no = m.group(1) or _extract_order_number(msg_low)
        return True, ord_no
    if any(p in msg_low for p in ["track order", "track my order", "track package", "where is my order", "where is order", "status of order", "order status"]):
        return True, _extract_order_number(msg_low)
    return False, None


def _is_restock_alert_query(msg_low: str) -> tuple[bool, str]:
    if any(p in msg_low for p in ["notify me when", "alert me when", "tell me when", "email me when", "let me know when"]):
        if any(w in msg_low for w in ["back in stock", "in stock", "restock", "restocked", "available"]):
            clean = re.sub(r"^(?:can you\s+)?(?:please\s+)?(?:notify|alert|tell|email|let)\s+(?:me\s+)?(?:when\s+)?", "", msg_low)
            clean = re.sub(r"\s+(?:is\s+)?(?:back\s+)?(?:in\s+stock|restocked|available)\s*$", "", clean)
            return True, clean.strip()
    return False, ""


def _is_standing_instruction_query(msg_low: str) -> bool:
    return any(p in msg_low for p in [
        "drops below", "price drop", "drops to", "remind me to reorder", "reorder in",
        "add this to my cart when", "add to cart when", "auto add when restocked",
        "auto add", "notify me when price",
    ])


def _is_edit_address_query(msg_low: str) -> bool:
    return any(p in msg_low for p in ["change address", "change shipping address", "update address", "edit address", "update delivery address"])


def _is_product_search_query(msg_low: str) -> bool:
    if any(q in msg_low for q in ["how to", "how do i", "when will", "why", "who are you", "what can you do", "where is my", "where are my"]):
        return False
    if _is_store_overview_query(msg_low) or _is_conversational_chitchat(msg_low):
        return False
    if re.search(r"\b(cart|bag|basket|checkout|orders?|track|tracking|refund|return|cancel|warranty|claim|login|register|logout|sign in|sign up|policy|policies|shipping|delivery|contact|support|email|address|phone|help|pay|payment|payments|upi|cod|cash|card|cards|otp|reorder|remind|reminder|drop|drops|alert|restock|swap)\b", msg_low):
        return False
    if _is_greeting(msg_low) or _is_assistant_help(msg_low) or _is_view_cart_query(msg_low) or _is_checkout_query(msg_low):
        return False
    if _is_policy_query(msg_low)[0]:
        return False
    if _SEARCH_LEAD_IN_PATTERN.search(msg_low):
        return True
    if re.match(r"^(?:search|find|show|look\s+for|looking\s+for|do\s+you\s+have)\s+(?:for\s+)?(.+)$", msg_low):
        return True
    if re.match(r"^(?:what|which)\s+(?:all\s+)?(.+?)\s+do\s+you\s+(?:have|sell|carry|offer)\??$", msg_low):
        return True
    words = msg_low.split()
    if 1 <= len(words) <= 5 and not is_safe_conversational_message(msg_low):
        return True
    return False


def _extract_search_product_query(user_message: str) -> tuple[str, bool]:
    """Returns (query, is_browse)."""
    msg = (user_message or "").strip()
    msg_low = msg.lower()
    if _SEARCH_LEAD_IN_PATTERN.search(msg_low):
        cleaned = _SEARCH_LEAD_IN_PATTERN.sub("", msg).strip()
    else:
        m = re.match(r"^(?:search|find|show|look\s+for|looking\s+for|do\s+you\s+have)\s+(?:for\s+)?(.+)$", msg, re.IGNORECASE)
        if not m:
            m = re.match(r"^(?:what|which)\s+(?:all\s+)?(.+?)\s+do\s+you\s+(?:have|sell|carry|offer)\??$", msg, re.IGNORECASE)
        cleaned = m.group(1).strip() if m else msg
    content_only = _SEARCH_FILLER_PATTERN.sub("", cleaned).strip(" .,!?")
    if not content_only:
        return ("", True)
    cleaned = re.sub(r"^\s*(?:a|an|the)\s+", "", cleaned, flags=re.IGNORECASE).strip(" .,!?")
    return (cleaned, False)


def _extract_cart_product_and_qty(user_message: str) -> tuple[str, int]:
    prod, qty = parse_cart_product_and_qty(user_message, is_remove=False, default_qty=1)
    return prod, (qty if qty is not None else 1)


def _is_edit_quantity_query(msg_low: str) -> tuple[bool, str, int]:
    m = re.search(r"\b(?:change|update|set|make|edit)\s+(?:the\s+)?quantity\s+(?:of\s+)?(.+?)\s+(?:to|as)\s+(\d+)\b", msg_low)
    if m:
        return True, m.group(1).strip(), int(m.group(2))
    m2 = re.search(r"\b(?:change|update|set|make|edit)\s+(.+?)\s+quantity\s+(?:to|as)\s+(\d+)\b", msg_low)
    if m2:
        return True, m2.group(1).strip(), int(m2.group(2))
    return False, "", 0


def _fast_classify(user_message: str, language: str = "en") -> dict | None:
    msg = str(user_message or "").strip()
    msg_low = msg.lower()
    if not msg_low:
        return None

    # 1. Store Policies
    is_pol, pol_topic = _is_policy_query(msg_low)
    if is_pol:
        entities = {"topic": pol_topic, "policy_type": pol_topic} if pol_topic else {}
        return {
            "intent": "policy_query",
            "action": "answer_policy_question",
            "entities": entities,
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 2. Greetings
    if _is_greeting(msg_low):
        return {
            "intent": "general_chat",
            "action": "assistant_help",
            "entities": {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 3. Capabilities / Help / Store & Catalog Overview / Casual Chit-Chat
    if _is_assistant_help(msg_low) or _is_store_overview_query(msg_low):
        return {
            "intent": "general_chat",
            "action": "assistant_help",
            "entities": {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    if _is_conversational_chitchat(msg_low):
        return {
            "intent": "fallback",
            "action": "clarify",
            "entities": {},
            "confidence": 0.9,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 4. Checkout
    if _is_checkout_query(msg_low):
        return {
            "intent": "payment_checkout",
            "action": "initiate_payment",
            "entities": {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 5. View Cart
    if _is_view_cart_query(msg_low):
        return {
            "intent": "cart_management",
            "action": "view_cart",
            "entities": {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 6. Clear Cart
    if _is_clear_cart_query(msg_low):
        return {
            "intent": "cart_management",
            "action": "clear_cart",
            "entities": {},
            "confidence": 0.95,
            "requires_confirmation": True,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 6b. Restock Alert
    is_restock, restock_prod = _is_restock_alert_query(msg_low)
    if is_restock:
        return {
            "intent": "restock_alert",
            "action": "subscribe_restock",
            "entities": {"product_name_or_id": restock_prod} if restock_prod else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 6c. Standing Instructions (Price drops, reorders, auto-add on restock)
    if _is_standing_instruction_query(msg_low):
        return {
            "intent": "standing_instruction",
            "action": "create_instruction",
            "entities": {"instruction": user_message},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 7. Add to Cart
    if _is_add_to_cart_query(msg_low):
        prod, qty = _extract_cart_product_and_qty(user_message)
        return {
            "intent": "cart_management",
            "action": "add_item",
            "entities": {"product_name_or_id": prod, "quantity": qty},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 8. Remove from Cart
    if _is_remove_from_cart_query(msg_low):
        prod, qty = _extract_remove_cart_product_and_qty(user_message)
        entities = {"product_name_or_id": prod}
        if qty is not None:
            entities["quantity"] = qty
        return {
            "intent": "cart_management",
            "action": "remove_item",
            "entities": entities,
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 8b. Edit Quantity in Cart
    is_eq, eq_prod, eq_qty = _is_edit_quantity_query(msg_low)
    if is_eq:
        return {
            "intent": "cart_management",
            "action": "edit_quantity",
            "entities": {"product_name_or_id": eq_prod, "quantity": eq_qty},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 10. Cancel Order
    if _is_cancel_order_query(msg_low):
        ord_no = _extract_order_number(user_message)
        return {
            "intent": "order_management",
            "action": "cancel_order",
            "entities": {"order_number": ord_no} if ord_no else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 11. Edit Address
    if _is_edit_address_query(msg_low):
        ord_no = _extract_order_number(user_message)
        return {
            "intent": "order_management",
            "action": "edit_address",
            "entities": {"order_number": ord_no} if ord_no else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 12. Return Inquiry / Eligibility
    if _is_return_inquiry(msg_low):
        ord_no = _extract_order_number(user_message)
        return {
            "intent": "order_management",
            "action": "check_return_eligibility",
            "entities": {"order_number": ord_no} if ord_no else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 13. Return Request
    if _is_return_request(msg_low):
        ord_no = _extract_order_number(user_message)
        return {
            "intent": "order_management",
            "action": "request_order_return",
            "entities": {"order_number": ord_no} if ord_no else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "action",
            "is_action": True,
        }

    # 14. Active / Recent Orders
    if _is_active_orders_query(msg_low) or _is_my_orders_query(msg_low):
        is_active = _is_active_orders_query(msg_low) or any(w in msg_low for w in ["active", "pending", "open", "in progress"])
        return {
            "intent": "order_tracking",
            "action": "list_recent_orders",
            "entities": {"filter": "active", "active_only": True} if is_active else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 15. Track Specific Order
    is_track, ord_no = _is_track_order_query(msg_low)
    if is_track:
        return {
            "intent": "order_tracking",
            "action": "track_order",
            "entities": {"order_number": ord_no} if ord_no else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 16. Product Availability
    if _is_availability_inquiry(msg_low):
        clean_p = _extract_availability_product(user_message)
        return {
            "intent": "product_search",
            "action": "check_availability",
            "entities": {"product_title": clean_p} if clean_p else {},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    # 17. Product Search & Catalog Recommendations
    if _is_product_search_query(msg_low):
        query, is_browse = _extract_search_product_query(user_message)
        if is_browse:
            return {
                "intent": "product_search",
                "action": "get_recommendations",
                "entities": {},
                "confidence": 0.95,
                "requires_confirmation": False,
                "language": language,
                "message_type": "normal",
                "is_action": False,
            }
        return {
            "intent": "product_search",
            "action": "search_products",
            "entities": {"query": query},
            "confidence": 0.95,
            "requires_confirmation": False,
            "language": language,
            "message_type": "normal",
            "is_action": False,
        }

    return None


def _fallback(confidence: float = 0.0, language: str = "en", user_message: str = "") -> dict:
    fast = _fast_classify(user_message, language=language)
    if fast:
        return fast
    return {
        "intent": "fallback",
        "action": "clarify",
        "entities": {},
        "confidence": confidence,
        "requires_confirmation": False,
        "language": language,
        "message_type": "normal",
        "is_action": False,
    }


# ---------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------
@observe(name="classify_intent")
def classify_intent(user_message: str, schema: dict | None = None, history: list | None = None) -> dict:
    """Classify a single user message. Returns a dict matching
    classification_output_format from the schema, with requires_confirmation
    filled in from the schema (never trusted from the model's own output),
    and message_type/is_action tagging whether it's an action or normal message."""
    schema = schema or load_schema()

    fast = _fast_classify(user_message)
    if fast:
        return fast

    # Optional context: the last few (role, text) turns, so follow-ups like
    # "the second one" can be resolved. Only the latest message is classified.
    user_content = user_message
    if history:
        convo = "\n".join(
            f"{'Shopper' if role == 'user' else 'Assistant'}: {str(text)[:200]}" for role, text in history[-6:]
        )
        user_content = f"Recent conversation (context only):\n{convo}\n\nLatest message to classify:\n{user_message}"

    try:
        response = llm_selector.create_chat_completion(
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": _system_prompt(schema)},
                {"role": "user", "content": user_content},
            ],
            temperature=0,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        raw = _strip_thinking(response.choices[0].message.content)
    except Exception as e:
        print(f"intent_classifier: LLM classification failed: {e!r}")
        return _fallback(user_message=user_message)

    result = _parse_json(raw)
    if result is None:
        print(f"intent_classifier: model returned unparseable content; raw={raw!r}")
        return _fallback(user_message=user_message)

    confidence = _confidence(result.get("confidence"))
    language = _language(result.get("language"))
    intent_name = str(result.get("intent") or "fallback")
    action_name = str(result.get("action") or "")

    intent = _find_intent(schema, intent_name)
    action = _find_action(schema, intent_name, action_name)

    # Intent is valid but the action is missing/wrong: if the intent has only
    # one action (e.g. policy_query) there's nothing to guess.
    if intent and action is None and len(intent["actions"]) == 1:
        action = intent["actions"][0]

    if confidence < schema.get("confidence_threshold", 0.6) or intent is None or action is None:
        return _fallback(confidence, language, user_message=user_message)

    msg_type = result.get("message_type")
    if msg_type not in ("action", "normal", "conversational"):
        msg_type = determine_message_type(intent["name"], action["name"], user_message)
    else:
        msg_type = "normal" if msg_type == "conversational" else msg_type

    is_action = (msg_type == "action")

    return {
        "intent": intent["name"],
        "action": action["name"],
        "entities": _clean_entities(result.get("entities"), intent, action),
        "confidence": confidence,
        "requires_confirmation": bool(action.get("requires_confirmation", False)),
        "language": language,
        "message_type": msg_type,
        "is_action": is_action,
    }


if __name__ == "__main__":
    # Quick manual test — run: python intent_classifier.py
    print(build_system_prompt(load_schema()))
    for msg in [
        "Where is my order #1042?",
        "Show me my recent orders",
        "Recommend something for me",
        "Add the red hoodie to my cart",
        "What's your refund policy?",
        "asdkfj",
    ]:
        print(f"\n> {msg}")
        print(json.dumps(classify_intent(msg), indent=2))
