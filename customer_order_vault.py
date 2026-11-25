"""
customer_order_vault.py
-----------------------
Dedicated module for:
1. Storing comprehensive customer order data and checkout details
   (name, email, contact phone, structured shipping address, and order history)
   across Appwrite (`customer_profiles`), Shopify order/customer records, and
   in-memory vault caching.
2. Pre-filling direct orders with stored customer information and asking for
   explicit customer confirmation BEFORE creating the order — allowing the
   customer to inspect and update any particular field (name, contact/phone,
   email, or shipping address) right in chat before placing the order.
"""

import json
import logging
import re
import time
from urllib.parse import quote, urlencode

import customer_profiles
import direct_order_service
import email_utils

logger = logging.getLogger("customer_order_vault")

# Pending order confirmations keyed by (shop_domain, session_id)
_PENDING_ORDERS: dict[tuple[str, str], dict] = {}
_PENDING_TTL_SECONDS = 600

# In-memory durable fallback/fast-read cache keyed by canonical store+customer key
_VAULT_PROFILES: dict[str, dict] = {}

_EMAIL_RE = re.compile(r"[\w.+\-]+@[\w\-]+\.[\w.\-]+")
_PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-()]{6,16}\d)")

_CONFIRM_PHRASES = {
    "yes", "y", "yeah", "yep", "sure", "ok", "okay", "confirm", "confirmed",
    "proceed", "go ahead", "looks good", "all good", "correct", "right",
    "place order", "place it", "create order", "make the order", "order it",
    "yes confirm", "yes proceed", "yes please", "haan", "ha", "theek hai",
}
_CANCEL_PHRASES = {
    "no", "n", "nope", "cancel", "stop", "never mind", "nevermind",
    "don't place", "dont place", "don't order", "dont order", "nahi",
}


# -----------------------------------------------------------------------------
# 1. Data Sanitization & Profile Normalization
# -----------------------------------------------------------------------------

def _safe_email(val: str | None) -> str:
    raw = str(val or "").strip().lower()
    if not raw or not _EMAIL_RE.fullmatch(raw):
        return ""
    if email_utils._is_dummy_email(raw):
        return ""
    return raw


def _clean_phone(val: str | None) -> str:
    raw = re.sub(r"[^\d+]", "", str(val or "").strip())
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7 or len(digits) > 15:
        return ""
    return raw


def _parse_address_text(raw_text: str, existing: dict | None = None) -> dict:
    """Parses a free-form address string into structured Shopify shipping fields."""
    text = re.sub(r"\s+", " ", str(raw_text or "")).strip(" ,.")
    base = dict(existing) if isinstance(existing, dict) else {}

    # Extract zip / postal / pincode if present at end or inline
    zip_code = base.get("zip", "")
    m_zip = re.search(r"\b(\d{5,6}(?:-\d{4})?)\b", text)
    if m_zip:
        zip_code = m_zip.group(1)

    parts = [p.strip() for p in text.split(",") if p.strip()]
    address1 = parts[0] if parts else text
    city = base.get("city", "")
    province = base.get("province", "")
    country = base.get("country", "")

    if len(parts) >= 2:
        # Handle fragments like "Mumbai", "Maharashtra 400001", "India"
        remaining = parts[1:]
        if remaining and re.fullmatch(r"[A-Za-z\s]{2,40}", remaining[-1]):
            last_low = remaining[-1].lower()
            if last_low in {"india", "usa", "united states", "uk", "united kingdom", "canada", "australia", "uae", "singapore"}:
                country = remaining.pop()
        if remaining:
            # Strip trailing postal digits from state/city token
            city = re.sub(r"\b\d{5,6}(?:-\d{4})?\b", "", remaining[0]).strip(" ,-") or city
        if len(remaining) >= 2:
            province = re.sub(r"\b\d{5,6}(?:-\d{4})?\b", "", remaining[1]).strip(" ,-") or province

    return {
        "first_name": base.get("first_name", ""),
        "last_name": base.get("last_name", ""),
        "name": base.get("name", ""),
        "address1": address1 or base.get("address1", ""),
        "address2": base.get("address2", ""),
        "city": city,
        "province": province,
        "zip": zip_code,
        "country": country,
        "phone": base.get("phone", ""),
    }


def _format_address_summary(addr: dict | str | None) -> str:
    if not addr:
        return ""
    if isinstance(addr, str):
        return addr.strip()
    if not isinstance(addr, dict):
        return ""
    parts = [
        addr.get("address1"),
        addr.get("address2"),
        addr.get("city"),
        addr.get("province"),
        addr.get("zip"),
        addr.get("country"),
    ]
    seen = []
    for p in parts:
        val = str(p or "").strip()
        if val and val not in seen:
            seen.append(val)
    return ", ".join(seen)


def _vault_keys(shop: str, customer_id: str | None = None, email: str | None = None, session_id: str | None = None) -> list[str]:
    shop_c = str(shop or "").strip().lower()
    keys = []
    if customer_id:
        keys.append(f"{shop_c}::cid:{str(customer_id).strip()}")
    clean_mail = _safe_email(email)
    if clean_mail:
        keys.append(f"{shop_c}::email:{clean_mail}")
    if session_id:
        keys.append(f"{shop_c}::sess:{str(session_id).strip()}")
    return keys


def _merge_details(primary: dict | None, secondary: dict | None) -> dict:
    """Merges two customer detail dicts without overwriting populated fields with blanks."""
    out = dict(secondary or {})
    for k, v in (primary or {}).items():
        if k == "shipping_address":
            if isinstance(v, dict) and v.get("address1"):
                merged_addr = dict(out.get("shipping_address") or {}) if isinstance(out.get("shipping_address"), dict) else {}
                for ak, av in v.items():
                    if av:
                        merged_addr[ak] = av
                out["shipping_address"] = merged_addr
            elif isinstance(v, str) and v.strip() and not out.get("shipping_address"):
                out["shipping_address"] = _parse_address_text(v)
        elif k == "email":
            clean_mail = _safe_email(v)
            if clean_mail:
                out["email"] = clean_mail
        elif k == "phone":
            clean_ph = _clean_phone(v)
            if clean_ph:
                out["phone"] = clean_ph
        elif v:
            out[k] = v
    return out


# -----------------------------------------------------------------------------
# 2. Persistent Storage & Auto-Sync (Orders, Contact, Address, Email)
# -----------------------------------------------------------------------------

async def save_customer_order_profile(
    shop: str,
    customer_id: str | None = None,
    email: str | None = None,
    session_id: str | None = None,
    details: dict | None = None,
    order_record: dict | None = None,
) -> dict:
    """Persists customer contact/shipping/email info and optional order data to vault & Appwrite."""
    if not shop:
        return {}

    det = dict(details or {})
    clean_email = _safe_email(email or det.get("email"))
    clean_phone = _clean_phone(det.get("phone"))
    cid = str(customer_id or det.get("customer_id") or "").strip() or None

    addr = det.get("shipping_address")
    if isinstance(addr, str) and addr.strip():
        addr = _parse_address_text(addr, existing=None)
    elif isinstance(addr, dict):
        addr = dict(addr)
        if clean_phone and not addr.get("phone"):
            addr["phone"] = clean_phone
        if det.get("first_name") and not addr.get("first_name"):
            addr["first_name"] = det["first_name"]
        if det.get("last_name") and not addr.get("last_name"):
            addr["last_name"] = det["last_name"]

    name = str(det.get("name") or "").strip()
    first_name = str(det.get("first_name") or "").strip()
    last_name = str(det.get("last_name") or "").strip()
    if name and not (first_name or last_name):
        parts = name.split()
        first_name = parts[0]
        last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    elif not name and (first_name or last_name):
        name = f"{first_name} {last_name}".strip()

    normalized = {
        "customer_id": cid,
        "email": clean_email,
        "phone": clean_phone or (addr.get("phone") if isinstance(addr, dict) else "") or "",
        "first_name": first_name,
        "last_name": last_name,
        "name": name,
        "shipping_address": addr if isinstance(addr, dict) and addr.get("address1") else None,
        "updated_at": int(time.time()),
    }

    # Merge into in-memory vault across all known keys for this customer
    existing_mem = {}
    for vk in _vault_keys(shop, cid, clean_email, session_id):
        if vk in _VAULT_PROFILES:
            existing_mem = _merge_details(_VAULT_PROFILES[vk], existing_mem)

    merged = _merge_details(normalized, existing_mem)
    if order_record:
        hist = list(merged.get("orders_history") or [])
        ord_no = str(order_record.get("order_number") or order_record.get("order_id") or "")
        hist = [o for o in hist if str(o.get("order_number") or o.get("order_id") or "") != ord_no]
        hist.insert(0, order_record)
        merged["orders_history"] = hist[:25]

    for vk in _vault_keys(shop, cid, clean_email, session_id):
        _VAULT_PROFILES[vk] = merged

    # Persist durably in Appwrite when customer identifier exists
    if cid or clean_email:
        try:
            existing_db = await customer_profiles.get_profile(shop, customer_id=cid, email=clean_email) or {}
            pref = existing_db.get("preferences")
            if isinstance(pref, str):
                try:
                    pref = json.loads(pref)
                except Exception:
                    pref = {}
            if not isinstance(pref, dict):
                pref = {}

            if merged.get("shipping_address"):
                pref["shipping_address_struct"] = merged["shipping_address"]
            pref["checkout_details"] = {
                "name": merged.get("name", ""),
                "first_name": merged.get("first_name", ""),
                "last_name": merged.get("last_name", ""),
                "email": merged.get("email", ""),
                "phone": merged.get("phone", ""),
            }

            recent_orders = existing_db.get("recent_orders") or []
            if isinstance(recent_orders, str):
                try:
                    recent_orders = json.loads(recent_orders)
                except Exception:
                    recent_orders = []
            if not isinstance(recent_orders, list):
                recent_orders = []

            if order_record:
                ord_no = str(order_record.get("order_number") or order_record.get("order_id") or "")
                recent_orders = [o for o in recent_orders if str(o.get("order_number") or o.get("order_id") or "") != ord_no]
                recent_orders.insert(0, order_record)
                recent_orders = recent_orders[:25]

            addr_summary = _format_address_summary(merged.get("shipping_address"))
            await customer_profiles.save_customer_profile(
                shop=shop,
                customer_id=cid,
                email=clean_email or existing_db.get("email"),
                first_name=merged.get("first_name") or existing_db.get("first_name"),
                last_name=merged.get("last_name") or existing_db.get("last_name"),
                name=merged.get("name") or existing_db.get("name"),
                phone=merged.get("phone") or existing_db.get("phone"),
                addresses=addr_summary or existing_db.get("addresses"),
                recent_orders=recent_orders if (order_record or recent_orders) else None,
                order_count=max(len(recent_orders), int(existing_db.get("order_count") or 0)) if order_record else None,
                preferences=pref,
            )
        except Exception as e:
            logger.debug("Appwrite vault save skipped/failed: %s", e)

    return merged


async def sync_from_shopify_order(shop: str, payload: dict) -> dict | None:
    """Extracts and persists complete customer contact, address, email, and order data
    from a Shopify order webhook payload or Admin order object."""
    if not shop or not isinstance(payload, dict):
        return None
    cust = payload.get("customer") or {}
    cid = str(cust.get("id") or "").strip() or None
    email = _safe_email(payload.get("email") or payload.get("contact_email") or cust.get("email"))
    ship = payload.get("shipping_address") or payload.get("billing_address") or cust.get("default_address") or {}
    phone = _clean_phone(
        payload.get("phone")
        or ship.get("phone")
        or cust.get("phone")
        or ""
    )

    first_name = (ship.get("first_name") or cust.get("first_name") or "").strip()
    last_name = (ship.get("last_name") or cust.get("last_name") or "").strip()
    name = (ship.get("name") or f"{first_name} {last_name}").strip()

    shipping_struct = None
    if isinstance(ship, dict) and ship.get("address1"):
        shipping_struct = {
            "first_name": first_name,
            "last_name": last_name,
            "name": name,
            "address1": ship.get("address1", ""),
            "address2": ship.get("address2", ""),
            "city": ship.get("city", ""),
            "province": ship.get("province", ""),
            "zip": ship.get("zip", ""),
            "country": ship.get("country", ""),
            "phone": phone,
        }

    ord_num = str(payload.get("order_number") or payload.get("name") or "").lstrip("#")
    order_record = {
        "order_number": ord_num,
        "order_id": str(payload.get("id") or ""),
        "created_at": payload.get("created_at") or "",
        "fulfillment_status": str(payload.get("fulfillment_status") or "unfulfilled"),
        "financial_status": str(payload.get("financial_status") or "paid"),
        "total_price": str(payload.get("total_price") or "0.00"),
        "currency": str(payload.get("currency") or "INR"),
        "email": email,
        "phone": phone,
        "shipping_address": shipping_struct,
        "items": [
            {
                "name": it.get("name") or it.get("title"),
                "quantity": it.get("quantity") or 1,
                "price": it.get("price"),
                "variant_id": it.get("variant_id"),
            }
            for it in (payload.get("line_items") or [])
        ],
    }

    details = {
        "customer_id": cid,
        "email": email,
        "phone": phone,
        "first_name": first_name,
        "last_name": last_name,
        "name": name,
        "shipping_address": shipping_struct,
    }
    return await save_customer_order_profile(
        shop=shop,
        customer_id=cid,
        email=email,
        details=details,
        order_record=order_record if ord_num else None,
    )


async def hydrate_customer_details(
    store,
    shop: str,
    session_id: str,
    customer_id: str | None = None,
    customer_email: str | None = None,
    customer_name: str | None = None,
) -> dict:
    """Combines stored customer info across cache, Appwrite, Shopify Customer API, and
    past Shopify orders so all contact, email, name, and address fields are pre-filled."""
    clean_mail = _safe_email(customer_email)
    combined: dict = {
        "customer_id": customer_id,
        "email": clean_mail,
        "first_name": "",
        "last_name": "",
        "name": (customer_name or "").strip(),
        "phone": "",
        "shipping_address": None,
    }
    if combined["name"]:
        parts = combined["name"].split()
        combined["first_name"] = parts[0]
        combined["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""

    # 1. In-memory vault cache (latest user edits/saves take highest priority)
    for vk in _vault_keys(shop, customer_id, clean_mail, session_id):
        if vk in _VAULT_PROFILES:
            combined = _merge_details(_VAULT_PROFILES[vk], combined)

    # 2. Appwrite stored customer profile (including preferences + recent_orders fallback)
    if customer_id or clean_mail:
        try:
            profile = await customer_profiles.get_profile(shop, customer_id=customer_id, email=clean_mail)
            if profile:
                pref = profile.get("preferences")
                if isinstance(pref, str):
                    try:
                        pref = json.loads(pref)
                    except Exception:
                        pref = {}
                pref_checkout = pref.get("checkout_details", {}) if isinstance(pref, dict) else {}
                pref_addr = pref.get("shipping_address_struct") if isinstance(pref, dict) else None

                db_details = {
                    "customer_id": profile.get("customer_id") or customer_id,
                    "email": _safe_email(pref_checkout.get("email") or profile.get("email")),
                    "phone": _clean_phone(pref_checkout.get("phone") or profile.get("phone")),
                    "first_name": pref_checkout.get("first_name") or profile.get("first_name") or "",
                    "last_name": pref_checkout.get("last_name") or profile.get("last_name") or "",
                    "name": pref_checkout.get("name") or profile.get("name") or "",
                    "shipping_address": pref_addr or profile.get("addresses"),
                }
                # Check recent_orders stored in Appwrite if phone/address still missing
                if not db_details.get("shipping_address") or not db_details.get("phone"):
                    for past_o in (profile.get("recent_orders") or []):
                        if isinstance(past_o, dict):
                            if not db_details.get("shipping_address") and past_o.get("shipping_address"):
                                db_details["shipping_address"] = past_o["shipping_address"]
                            if not db_details.get("phone") and past_o.get("phone"):
                                db_details["phone"] = _clean_phone(past_o["phone"])
                            if not db_details.get("email") and past_o.get("email"):
                                db_details["email"] = _safe_email(past_o["email"])
                            if db_details.get("shipping_address") and db_details.get("phone"):
                                break

                combined = _merge_details(combined, db_details)
        except Exception as e:
            logger.debug("Vault Appwrite lookup failed: %s", e)

    # 3. Direct Order Service (Shopify Admin Customers API)
    try:
        resolved = await direct_order_service.resolve_customer_order_details(
            store=store,
            shop=shop,
            customer_id=customer_id,
            customer_email=combined.get("email") or clean_mail,
            customer_name=combined.get("name") or customer_name,
        )
        combined = _merge_details(combined, resolved)
    except Exception as e:
        logger.debug("direct_order_service customer lookup failed: %s", e)

    # 4. Shopify past orders fallback when shipping address or phone is still incomplete
    if store and getattr(store, "access_token", None) and (not combined.get("shipping_address") or not combined.get("phone")):
        try:
            import shopify_actions
            params = {"status": "any", "limit": 5}
            if customer_id and str(customer_id).isdigit():
                params["customer_id"] = str(customer_id)
            elif combined.get("email"):
                params["email"] = combined["email"]
            else:
                params = None

            if params:
                resp = await shopify_actions._get(store, "orders.json", params)
                if resp.status_code == 200:
                    orders = resp.json().get("orders", [])
                    for ord_obj in orders:
                        synced = await sync_from_shopify_order(shop, ord_obj)
                        if synced:
                            combined = _merge_details(combined, synced)
                        if combined.get("shipping_address") and combined.get("phone"):
                            break
        except Exception as e:
            logger.debug("Shopify past order hydration failed: %s", e)

    # Normalize final name and address
    if not combined.get("name") and (combined.get("first_name") or combined.get("last_name")):
        combined["name"] = f"{combined.get('first_name', '')} {combined.get('last_name', '')}".strip()

    # Persist hydrated snapshot so future turns/orders already have it cached
    if customer_id or combined.get("email") or combined.get("phone") or combined.get("shipping_address"):
        for vk in _vault_keys(shop, customer_id, combined.get("email"), session_id):
            _VAULT_PROFILES[vk] = _merge_details(combined, _VAULT_PROFILES.get(vk))

    return combined


# -----------------------------------------------------------------------------
# 3. Pre-Order Confirmation Message Formatting & Field Editing
# -----------------------------------------------------------------------------

def format_order_confirmation_message(
    order_items: list[dict],
    total_price: str,
    currency: str,
    details: dict,
    prefix_note: str = "",
) -> str:
    curr_sym = "₹" if str(currency or "INR").upper() == "INR" else ("$" if str(currency).upper() == "USD" else f"{currency} ")
    item_lines = []
    for it in order_items:
        qty = int(it.get("quantity") or 1)
        title = it.get("title") or it.get("name") or "Product"
        variant_lbl = f" ({it['variant_title']})" if it.get("variant_title") and str(it["variant_title"]).lower() != "default title" else ""
        item_lines.append(f"• {qty}x {title}{variant_lbl}")

    name_str = details.get("name") or "Not set"
    email_str = details.get("email") or "Not set"
    phone_str = details.get("phone") or "Not set"
    addr_str = _format_address_summary(details.get("shipping_address")) or "Not set"

    intro = f"{prefix_note}\n\n" if prefix_note else "Here is your order summary with your saved details:\n\n"
    return (
        f"{intro}"
        f"🛒 Order Summary:\n"
        + "\n".join(item_lines)
        + f"\nTotal: {curr_sym}{total_price}\n\n"
        f"📋 Customer & Delivery Details:\n"
        f"• Name: {name_str}\n"
        f"• Email: {email_str}\n"
        f"• Contact: {phone_str}\n"
        f"• Address: {addr_str}\n\n"
        f"Please confirm if you'd like me to place this order with these details (reply 'yes' / 'confirm' or click Yes), "
        f"or tell me any detail you'd like to change (e.g., 'change address to ...', 'change phone to ...', 'change email to ...', or 'change name to ...')."
    )


def _extract_field_updates(message: str, awaiting_field: str | None = None, existing_details: dict | None = None) -> tuple[dict, str | None, list[str]]:
    """Parses explicit or awaited edits to name, email, phone/contact, or address.
    Returns: (updates_dict, new_awaiting_field_or_None, changed_labels_list)
    """
    msg = (message or "").strip()
    msg_low = msg.lower()
    updates: dict = {}
    changed: list[str] = []
    existing = dict(existing_details or {})

    # 1. Explicit edit commands (supports multi-field edits separated by 'and', ';', or commas before field keywords)
    email_cmd = re.search(
        r"\b(?:(?:change|update|edit|set|use|add|provide|put|new|my)\s+(?:the\s+|my\s+)?)?(?:e-?mail(?:\s+address)?|mail)\s*(?:to|as|is|:|=)\s*([\w.+\-]+@[\w\-]+\.[\w.\-]+)",
        msg,
        re.IGNORECASE,
    )
    if email_cmd:
        cand_mail = email_cmd.group(1).strip().lower()
        if not email_utils._is_dummy_email(cand_mail):
            updates["email"] = cand_mail
            changed.append("email")
        else:
            return {}, "invalid_email", []

    phone_cmd = re.search(
        r"\b(?:(?:change|update|edit|set|use|add|provide|put|new|my)\s+(?:the\s+|my\s+)?)?(?:contact(?:\s+number|\s+no\.?|\s+info|\s+details)?|phone(?:\s+number|\s+no\.?)?|mobile(?:\s+number|\s+no\.?)?|number|tel)\s*(?:to|as|is|:|=)?\s*(\+?\d[\d\s\-()]{6,16}\d)",
        msg,
        re.IGNORECASE,
    )
    if phone_cmd:
        ph = _clean_phone(phone_cmd.group(1))
        if ph:
            updates["phone"] = ph
            changed.append("contact")

    addr_cmd = re.search(
        r"\b(?:(?:change|update|edit|set|use|add|provide|put|new|deliver\s+to|ship\s+to|my)\s+(?:the\s+|my\s+)?)?(?:shipping\s+|delivery\s+)?address\s*(?:to|as|is|:|=)\s*(.+?)(?=(?:\s*(?:,|;|and)\s*(?:change|update|edit|set|phone|contact|mobile|email|name)\b)|$)",
        msg,
        re.IGNORECASE,
    )
    if not addr_cmd:
        addr_cmd = re.search(
            r"\b(?:change|update|edit|set|use|deliver\s+to|ship\s+to)\s+(?:the\s+|my\s+)?(?:shipping\s+|delivery\s+)?address\s+(.+?)(?=(?:\s*(?:,|;|and)\s*(?:change|update|edit|set|phone|contact|mobile|email|name)\b)|$)",
            msg,
            re.IGNORECASE,
        )
    if addr_cmd and len(addr_cmd.group(1).strip()) >= 5:
        raw_addr = addr_cmd.group(1).strip(" .,")
        # Ensure we didn't just capture a conversational word like "instead" or "please"
        if raw_addr.lower() not in {"please", "now", "instead", "first", "details"}:
            updates["shipping_address"] = _parse_address_text(raw_addr, existing.get("shipping_address"))
            changed.append("address")

    name_cmd = re.search(
        r"\b(?:(?:change|update|edit|set|use|add|provide|put|new|my)\s+(?:the\s+|my\s+)?)?(?:full\s+)?name\s*(?:from\s+[A-Za-z\s.'\-]+\s+)?(?:to|as|is|:|=)\s*([A-Za-z][A-Za-z\s.'\-]{1,60}?)(?=(?:\s*(?:,|;|and)\s*(?:change|update|edit|set|phone|contact|mobile|email|address)\b)|$)",
        msg,
        re.IGNORECASE,
    )
    if name_cmd:
        nm = name_cmd.group(1).strip(" .,")
        if nm and nm.lower() not in {"please", "now", "instead"}:
            updates["name"] = nm
            parts = nm.split()
            updates["first_name"] = parts[0]
            updates["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
            changed.append("name")

    # Individual city / pincode / zip / state tweaks on existing address
    zip_cmd = re.search(r"\b(?:change|update|edit|set)\s+(?:my\s+)?(?:zip|pin\s*code|pincode|postal\s*code)\s*(?:to|as|is|:|=)?\s*(\d{5,6}(?:-\d{4})?)\b", msg, re.IGNORECASE)
    if zip_cmd:
        base_addr = dict(updates.get("shipping_address") or existing.get("shipping_address") or {})
        base_addr["zip"] = zip_cmd.group(1)
        if not base_addr.get("address1"):
            base_addr["address1"] = base_addr.get("city") or zip_cmd.group(1)
        updates["shipping_address"] = base_addr
        if "address" not in changed:
            changed.append("pincode/zip")

    city_cmd = re.search(r"\b(?:change|update|edit|set)\s+(?:my\s+)?city\s*(?:to|as|is|:|=)\s*([A-Za-z\s]{2,40}?)(?=(?:\s*(?:,|;|and)|$))", msg, re.IGNORECASE)
    if city_cmd:
        base_addr = dict(updates.get("shipping_address") or existing.get("shipping_address") or {})
        base_addr["city"] = city_cmd.group(1).strip()
        if not base_addr.get("address1"):
            base_addr["address1"] = base_addr["city"]
        updates["shipping_address"] = base_addr
        if "address" not in changed:
            changed.append("city")

    # 2. If user is responding to a direct field prompt (`awaiting_field`)
    if not updates and awaiting_field:
        if awaiting_field in ("email", "invalid_email"):
            em = _EMAIL_RE.search(msg)
            if em:
                if not email_utils._is_dummy_email(em.group(0)):
                    updates["email"] = em.group(0).lower()
                    changed.append("email")
                else:
                    return {}, "invalid_email", []
        elif awaiting_field == "phone":
            ph = _clean_phone(msg)
            if ph:
                updates["phone"] = ph
                changed.append("contact")
            elif len(msg) <= 40 and not any(w in msg_low for w in ("product", "shirt", "short", "track", "return", "cart", "show", "search")):
                return {}, "phone", []
        elif awaiting_field == "address" and len(msg) >= 5:
            updates["shipping_address"] = _parse_address_text(msg, existing.get("shipping_address"))
            changed.append("address")
        elif awaiting_field == "name" and len(msg) >= 2:
            nm = msg.strip(" .,")
            updates["name"] = nm
            parts = nm.split()
            updates["first_name"] = parts[0]
            updates["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
            changed.append("name")

    # 3. Bare edit intent without providing the new value yet (e.g. "change address", "change my phone number")
    if not updates:
        if any(k in msg_low for k in ["change", "edit", "update", "modify", "wrong", "incorrect"]):
            if any(w in msg_low for w in ["address", "street", "city", "pincode", "zip", "location"]):
                return {}, "address", []
            if any(w in msg_low for w in ["phone", "contact", "mobile", "number"]):
                return {}, "phone", []
            if any(w in msg_low for w in ["email", "e-mail", "mail"]):
                return {}, "email", []
            if "name" in msg_low:
                return {}, "name", []
            if any(w in msg_low for w in ["detail", "details", "info", "information"]):
                return {}, "any", []

        # Single bare email / phone typed while confirmation summary is open
        bare_email = _EMAIL_RE.fullmatch(msg.strip())
        if bare_email:
            if not email_utils._is_dummy_email(bare_email.group(0)):
                return {"email": bare_email.group(0).lower()}, None, ["email"]
            return {}, "invalid_email", []
        if re.fullmatch(r"\+?\d[\d\s\-()]{6,16}\d", msg.strip()):
            ph = _clean_phone(msg)
            if ph:
                return {"phone": ph}, None, ["contact"]
        if awaiting_field in ("email", "invalid_email") and len(msg.split()) <= 5 and ("@" in msg or "." in msg):
            return {}, "invalid_email", []

    return updates, None, changed


# -----------------------------------------------------------------------------
# 4. Shopify Draft Order Creation & Checkout Redirect on Confirmation
# -----------------------------------------------------------------------------

async def create_confirmed_shopify_order(store, shop: str, pending_order: dict) -> dict:
    """Creates a pre-filled Draft Order (supporting 1 or multiple items) using the
    confirmed customer details, persists order + profile info, and redirects to pay."""
    import shopify_actions

    order_items = pending_order.get("order_items") or []
    cust_details = dict(pending_order.get("customer_details") or {})
    total_price = str(pending_order.get("total_price") or "0.00")
    currency = str(pending_order.get("currency") or "INR")
    session_id = pending_order.get("session_id") or ""
    customer_id = cust_details.get("customer_id") or pending_order.get("customer_id")

    # Save confirmed customer details back into persistent vault first
    cust_details = await save_customer_order_profile(
        shop=shop,
        customer_id=customer_id,
        email=cust_details.get("email"),
        session_id=session_id,
        details=cust_details,
    )

    line_items_payload = []
    for it in order_items:
        vid = it.get("variant_id")
        qty = int(it.get("quantity") or 1)
        if vid and str(vid).isdigit():
            line_items_payload.append({"variant_id": int(vid), "quantity": qty})
        else:
            line_items_payload.append({
                "title": it.get("title") or it.get("name") or "Product",
                "quantity": qty,
                "price": str(it.get("price") or "0.00"),
            })

    phone = _clean_phone(cust_details.get("phone"))
    email = _safe_email(cust_details.get("email"))
    addr = cust_details.get("shipping_address")

    draft_payload = {
        "draft_order": {
            "line_items": line_items_payload,
            "use_customer_default_address": not bool(addr),
            "tags": "ai-agent-direct-order, confirmed-details, prefilled-checkout",
            "note": (
                f"Created by AI Store Assistant after customer confirmation. "
                f"Contact: {phone or 'N/A'}"
            ),
        }
    }

    cid = cust_details.get("customer_id")
    if cid and str(cid).isdigit():
        draft_payload["draft_order"]["customer"] = {"id": int(cid)}
    if email:
        draft_payload["draft_order"]["email"] = email
    if isinstance(addr, dict) and addr.get("address1"):
        clean_addr = {
            "first_name": addr.get("first_name") or cust_details.get("first_name") or "",
            "last_name": addr.get("last_name") or cust_details.get("last_name") or "",
            "address1": addr.get("address1", ""),
            "address2": addr.get("address2", ""),
            "city": addr.get("city", ""),
            "province": addr.get("province", ""),
            "zip": addr.get("zip", ""),
            "country": addr.get("country", ""),
            "phone": phone or addr.get("phone") or "",
        }
        draft_payload["draft_order"]["shipping_address"] = clean_addr
        draft_payload["draft_order"]["billing_address"] = clean_addr

    invoice_url = None
    draft_id = None
    if store and getattr(store, "access_token", None):
        try:
            resp = await shopify_actions._post(store, "draft_orders.json", draft_payload)
            if resp.status_code in (200, 201):
                draft = resp.json().get("draft_order", {})
                invoice_url = draft.get("invoice_url")
                if draft.get("total_price"):
                    total_price = str(draft["total_price"])
                if draft.get("currency"):
                    currency = str(draft["currency"])
                draft_id = draft.get("id")
        except Exception as e:
            logger.debug("Confirmed Draft Order creation failed: %s", e)

    if invoice_url:
        payment_url = invoice_url
    elif len(order_items) == 1 and order_items[0].get("variant_id"):
        payment_url = direct_order_service.build_prefilled_checkout_url(
            shop=shop,
            variant_id=int(order_items[0]["variant_id"]),
            quantity=int(order_items[0].get("quantity") or 1),
            customer_details=cust_details,
        )
    else:
        params = {}
        if email:
            params["checkout[email]"] = email
        if isinstance(addr, dict) and addr.get("address1"):
            for k in ("first_name", "last_name", "address1", "city", "province", "zip", "country", "phone"):
                if addr.get(k):
                    params[f"checkout[shipping_address][{k}]"] = addr[k]
        if phone and "checkout[shipping_address][phone]" not in params:
            params["checkout[shipping_address][phone]"] = phone
        qs = urlencode(params) if params else ""
        payment_url = f"https://{shop}/checkout" + (f"?{qs}" if qs else "")

    # Record created order data into customer's stored profile/vault
    saved_order_record = {
        "order_number": str(draft_id or f"PENDING-{int(time.time())}"),
        "order_id": str(draft_id or ""),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "fulfillment_status": "unfulfilled",
        "financial_status": "pending_payment",
        "total_price": total_price,
        "currency": currency,
        "email": email,
        "phone": phone,
        "shipping_address": addr if isinstance(addr, dict) else None,
        "items": order_items,
    }
    await save_customer_order_profile(
        shop=shop,
        customer_id=customer_id,
        email=email,
        session_id=session_id,
        details=cust_details,
        order_record=saved_order_record,
    )

    first_vid = order_items[0].get("variant_id") if len(order_items) == 1 and not pending_order.get("from_cart") else None
    first_qty = int(order_items[0].get("quantity") or 1) if first_vid else None
    curr_sym = "₹" if str(currency).upper() == "INR" else ("$" if str(currency).upper() == "USD" else f"{currency} ")
    names_summary = ", ".join(f"{int(it.get('quantity') or 1)}x '{it.get('title') or it.get('name')}'" for it in order_items)

    widget_action = {"type": "checkout", "url": payment_url}
    if first_vid:
        widget_action["variant_id"] = int(first_vid)
        widget_action["quantity"] = first_qty

    return {
        "status": "order_created_redirect",
        "reply": (
            f"Confirmed! I've created your order for {names_summary} (Total: {curr_sym}{total_price}) "
            f"with your details filled in. Taking you directly to the payment page now..."
        ),
        "draft_order_id": draft_id,
        "total_price": total_price,
        "currency": currency,
        "checkout_url": payment_url,
        "customer_details": cust_details,
        "widget_action": widget_action,
        "customer_prefilled": bool(email or phone or addr),
        "message_type": "action",
        "is_action": True,
    }


# -----------------------------------------------------------------------------
# 5. Public Orchestration Hooks for chatbot_widget.py
# -----------------------------------------------------------------------------

def _prune_pending() -> None:
    now = time.time()
    for k in [k for k, v in _PENDING_ORDERS.items() if v.get("expires_at", 0) < now]:
        _PENDING_ORDERS.pop(k, None)


def has_pending_order(shop: str, session_id: str, customer_id: str | None = None, customer_email: str | None = None) -> bool:
    _prune_pending()
    entry = _PENDING_ORDERS.get((shop, session_id))
    if not entry:
        return False
    # Prevent cross-account leakage if user switched accounts on same session
    old_cid = entry.get("customer_id")
    if old_cid and customer_id and str(old_cid) != str(customer_id):
        _PENDING_ORDERS.pop((shop, session_id), None)
        return False
    return True


async def start_order_with_confirmation(
    store,
    message: str,
    session_id: str,
    customer_id: str | None = None,
    customer_email: str | None = None,
    customer_name: str | None = None,
    last_product: dict | None = None,
    cart_data: dict | None = None,
) -> dict:
    """Starts a direct order request: validates stock & items, fills stored customer details,
    and returns a confirmation_required prompt before creating the order."""
    import shopify_actions

    shop = getattr(store, "shop_domain", None) or getattr(store, "shop", "")
    is_req, prod_query, qty = direct_order_service.is_direct_order_request(message)
    if not is_req:
        return {}

    order_items = []
    from_cart = False
    total_price_float = 0.0
    currency = "INR"

    if not prod_query:
        cart_items = (cart_data or {}).get("items") or []
        if cart_items:
            from_cart = True
            currency = (cart_data or {}).get("currency") or "INR"
            for it in cart_items:
                it_qty = int(it.get("quantity") or 1)
                raw_p = it.get("price") or 0
                if isinstance(raw_p, int) and raw_p > 500:
                    # Shopify /cart.js prices are in minor units (paise/cents)
                    unit_p = raw_p / 100.0
                else:
                    try:
                        unit_p = float(str(raw_p).replace("₹", "").replace("$", "").strip() or 0)
                    except (TypeError, ValueError):
                        unit_p = 0.0
                total_price_float += unit_p * it_qty
                order_items.append({
                    "title": it.get("product_title") or it.get("name") or it.get("title") or "Product",
                    "variant_id": it.get("variant_id") or it.get("id"),
                    "variant_title": it.get("variant_title") or "",
                    "quantity": it_qty,
                    "price": f"{unit_p:.2f}",
                })
        elif last_product and (last_product.get("name") or last_product.get("title")):
            prod_query = last_product.get("name") or last_product.get("title")
        else:
            return {
                "status": "cart_empty",
                "reply": "Your cart is currently empty. Which product would you like me to order for you?",
                "message_type": "normal",
            }

    if not order_items:
        if prod_query.lower() in ("this", "this product", "it", "that", "the item", "the product") and last_product:
            prod_query = last_product.get("name") or last_product.get("title") or prod_query

        clean_q, size_hint, color_hint = shopify_actions._extract_variant_hints(prod_query)
        prod, variant, _, _ = await shopify_actions._find_store_product(
            store, clean_q, size=size_hint, color=color_hint
        )
        if not prod or not variant:
            return {
                "status": "not_found",
                "reply": f"I couldn't find \"{prod_query}\" in our store catalog. Please check the product name or ask me to search our collection.",
                "message_type": "normal",
            }

        if not direct_order_service.is_variant_in_stock(variant, prod):
            prod_title = prod.get("title") or prod_query
            return {
                "status": "out_of_stock",
                "reply": f"I checked our inventory for '{prod_title}', but it is currently out of stock at the moment. Would you like me to notify you as soon as fresh stock arrives?",
                "message_type": "normal",
                "product_title": prod_title,
                "in_stock": False,
            }

        raw_vid = variant.get("id")
        variant_id = int(str(raw_vid).split("/")[-1]) if raw_vid else None
        if not variant_id:
            return {
                "status": "error",
                "reply": "I couldn't resolve the variant details for that product. Please try selecting it from the catalog.",
            }

        prod_title = prod.get("title") or prod_query
        price_val = variant.get("price") or "0.00"
        try:
            unit_price = float(str(price_val).replace("₹", "").replace("$", "").strip() or 0)
        except (TypeError, ValueError):
            unit_price = 0.0
        total_price_float = unit_price * qty
        order_items = [{
            "title": prod_title,
            "product_id": prod.get("id"),
            "variant_id": variant_id,
            "variant_title": variant.get("title") or "",
            "quantity": qty,
            "price": f"{unit_price:.2f}",
        }]

    total_price = f"{total_price_float:.2f}"
    cust_details = await hydrate_customer_details(
        store=store,
        shop=shop,
        session_id=session_id,
        customer_id=customer_id,
        customer_email=customer_email,
        customer_name=customer_name,
    )

    _PENDING_ORDERS[(shop, session_id)] = {
        "shop": shop,
        "session_id": session_id,
        "customer_id": customer_id,
        "order_items": order_items,
        "from_cart": from_cart,
        "total_price": total_price,
        "currency": currency,
        "customer_details": cust_details,
        "awaiting_field": None,
        "expires_at": time.time() + _PENDING_TTL_SECONDS,
    }

    reply = format_order_confirmation_message(order_items, total_price, currency, cust_details)
    return {
        "status": "confirmation_required",
        "reply": reply,
        "customer_details": cust_details,
        "order_items": order_items,
        "total_price": total_price,
        "currency": currency,
        "message_type": "action",
        "is_action": True,
    }


async def handle_pending_order_message(
    store,
    shop: str,
    session_id: str,
    message: str,
    customer_id: str | None = None,
    customer_email: str | None = None,
) -> dict | None:
    """Processes confirmation, cancellation, or field modifications while an order draft is pending."""
    if not has_pending_order(shop, session_id, customer_id=customer_id, customer_email=customer_email):
        return None

    pending = _PENDING_ORDERS[(shop, session_id)]
    msg = (message or "").strip()
    msg_low = msg.lower().strip(" .,!?")
    awaiting = pending.get("awaiting_field")

    # 1. Explicit confirmation ("yes", "confirm", "proceed", "place order", etc.)
    if msg_low in _CONFIRM_PHRASES or (
        not awaiting and any(p in msg_low for p in ("yes confirm", "confirm order", "yes place", "details are correct", "looks right", "go ahead and place"))
    ):
        _PENDING_ORDERS.pop((shop, session_id), None)
        return await create_confirmed_shopify_order(store, shop, pending)

    # 2. Explicit cancellation
    if msg_low in _CANCEL_PHRASES:
        _PENDING_ORDERS.pop((shop, session_id), None)
        return {
            "status": "cancelled",
            "reply": "No problem — I've cancelled that order request. Let me know if you'd like anything else.",
            "message_type": "normal",
        }

    # 3. Check for field updates or request to edit a particular field
    updates, next_await, changed = _extract_field_updates(
        msg, awaiting_field=awaiting, existing_details=pending.get("customer_details")
    )

    if updates:
        merged_details = _merge_details(updates, pending.get("customer_details"))
        merged_details = await save_customer_order_profile(
            shop=shop,
            customer_id=customer_id or pending.get("customer_id"),
            email=merged_details.get("email") or customer_email,
            session_id=session_id,
            details=merged_details,
        )
        pending["customer_details"] = merged_details
        pending["awaiting_field"] = None
        pending["expires_at"] = time.time() + _PENDING_TTL_SECONDS

        changed_str = ", ".join(changed) if changed else "details"
        reply = format_order_confirmation_message(
            pending["order_items"],
            pending["total_price"],
            pending["currency"],
            merged_details,
            prefix_note=f"Updated your {changed_str} and saved it for future orders!",
        )
        return {
            "status": "confirmation_required",
            "reply": reply,
            "customer_details": merged_details,
            "order_items": pending["order_items"],
            "updated_fields": changed,
            "message_type": "action",
            "is_action": True,
        }

    if next_await:
        normalized_await = "email" if next_await == "invalid_email" else next_await
        pending["awaiting_field"] = normalized_await
        pending["expires_at"] = time.time() + _PENDING_TTL_SECONDS
        field_prompts = {
            "address": "Sure! Please type the new shipping address you'd like me to use (including street, city, and pincode/zip).",
            "phone": "Sure! Please share the new contact/phone number you'd like me to use.",
            "email": "Sure! Please share the new email address you'd like me to use for this order.",
            "invalid_email": "That looks like a placeholder email address. Please enter a real email address for your order.",
            "name": "Sure! What full name should I put on this order?",
            "any": "Sure! Which detail would you like to update (name, email, contact number, or shipping address) and what should I change it to?",
        }
        return {
            "status": "awaiting_detail_update",
            "reply": field_prompts.get(next_await, field_prompts["any"]),
            "awaiting_field": normalized_await,
            "message_type": "normal",
        }

    # Unrelated message (user changed topic): release pending state so normal routing handles it
    _PENDING_ORDERS.pop((shop, session_id), None)
    return None


async def handle_confirm_button(
    store,
    shop: str,
    session_id: str,
    confirmed: bool,
    customer_id: str | None = None,
    customer_email: str | None = None,
) -> dict | None:
    """Handles Yes/No button clicks from POST /confirm when a vaulted order is awaiting confirmation."""
    if not has_pending_order(shop, session_id, customer_id=customer_id, customer_email=customer_email):
        return None
    pending = _PENDING_ORDERS.pop((shop, session_id), None)
    if not pending:
        return None
    if not confirmed:
        return {
            "status": "cancelled",
            "reply": "No problem — that order was not placed. Let me know if you'd like to update your details or try again.",
            "language": "en",
        }
    return await create_confirmed_shopify_order(store, shop, pending)
