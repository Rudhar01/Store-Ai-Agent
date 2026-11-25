"""
webhooks.py
-----------
Same four Shopify webhooks as before, now backed by Appwrite:

  POST /webhooks/app/uninstalled       - marks the store uninstalled,
                                          drops the (now-revoked) token
  POST /webhooks/customers/data_request - GDPR: export request (stubbed)
  POST /webhooks/customers/redact       - GDPR: delete customer data (stubbed)
  POST /webhooks/shop/redact             - GDPR: delete the whole store's
                                            data — this one now actually
                                            deletes the Appwrite document
"""

import base64
import hashlib
import hmac
import os

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

import repository_appwrite as repo
import customer_profiles
import json

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

SHOPIFY_API_SECRET = os.environ.get("SHOPIFY_API_SECRET", "")


async def _verify(request: Request) -> bytes | None:
    body = await request.body()
    sent_hmac = request.headers.get("X-Shopify-Hmac-Sha256", "")
    digest = hmac.new(SHOPIFY_API_SECRET.encode(), body, hashlib.sha256).digest()
    computed = base64.b64encode(digest).decode()
    if not hmac.compare_digest(computed, sent_hmac):
        return None
    return body


@router.post("/app/uninstalled")
async def app_uninstalled(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)

    shop = request.headers.get("X-Shopify-Shop-Domain")
    if shop:
        repo.mark_shop_uninstalled(shop)
    return PlainTextResponse("ok")


@router.post("/customers/data_request")
async def customers_data_request(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    # This app doesn't retain shopper-identifying chat data beyond the
    # order tags/notes written for warranty claims. Add real export
    # logic here if that changes.
    return PlainTextResponse("ok")


@router.post("/customers/redact")
async def customers_redact(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop=request.headers.get("X-Shopify-Shop-Domain") or ""
    try:
        payload=json.loads(body or b"{}")
        customer_id=(payload.get("customer") or {}).get("id")
        if shop and customer_id:
            await customer_profiles.delete_profile(shop,str(customer_id))
    except Exception as e:
        print(f"webhooks: customer redact failed: {e!r}")
    return PlainTextResponse("ok")


@router.post("/shop/redact")
async def shop_redact(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop = request.headers.get("X-Shopify-Shop-Domain")
    if shop:
        repo.delete_shop(shop)
    return PlainTextResponse("ok")


@router.post("/products/update")
@router.post("/products/create")
@router.post("/products/delete")
async def products_webhook(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop = request.headers.get("X-Shopify-Shop-Domain")
    if shop:
        import behavioral_recommender
        import email_utils
        behavioral_recommender.invalidate_catalog_cache(shop)
        try:
            payload = json.loads(body or b"{}")
            prod_id = str(payload.get("id") or "")
            prod_title = payload.get("title") or ""
            img_src = (payload.get("image") or {}).get("src", "")
            prod_url = f"https://{shop}/products/{payload.get('handle', '')}" if payload.get("handle") else ""
            reply_to = repo.get_store_owner_email(shop)
            store_name = repo.get_store_display_name(shop)

            # Check price-drop standing instructions
            for v in (payload.get("variants") or []):
                try:
                    current_price = float(v.get("price") or 0.0)
                except Exception:
                    continue
                instructions = repo.list_standing_instructions(store_id=shop, instruction_type="price_drop", status="active")
                for inst in instructions:
                    match = False
                    if inst.get("product_id") and str(inst.get("product_id")) == prod_id:
                        match = True
                    elif inst.get("product_title") and inst["product_title"].lower() in prod_title.lower():
                        match = True
                    if match:
                        try:
                            target = float(inst.get("target_price") or 0.0)
                        except Exception:
                            target = 0.0
                        if target and current_price <= target:
                            email_utils.send_price_drop_email(
                                to_email=inst["customer_email"],
                                store_name=store_name,
                                product_title=prod_title,
                                new_price=f"₹{current_price:.2f}",
                                old_price=f"₹{target:.2f}" if target else "",
                                product_url=prod_url,
                                product_image=img_src,
                                reply_to=reply_to,
                            )
                            repo.mark_standing_instruction_triggered(inst.get("$id"))

            # Check restock alerts for this product if any variant is in stock
            any_in_stock = any(
                (v.get("inventory_quantity") is not None and int(v.get("inventory_quantity") or 0) > 0)
                or v.get("availableForSale") is True
                or (v.get("inventory_policy") or "").lower() == "continue"
                for v in (payload.get("variants") or [])
            )
            if any_in_stock:
                alerts = repo.list_restock_alerts(store_id=shop, status="active")
                for a in alerts:
                    match = False
                    if a.get("product_id") and str(a.get("product_id")) == prod_id:
                        match = True
                    elif a.get("product_title") and (
                        a["product_title"].lower() in prod_title.lower()
                        or prod_title.lower() in a["product_title"].lower()
                    ):
                        match = True
                    if match:
                        p_url = a.get("product_url") or prod_url or f"https://{shop}"
                        p_img = a.get("product_image") or img_src
                        p_price = a.get("price") or ""
                        email_utils.send_restock_notification_email(
                            to_email=a["customer_email"],
                            store_name=store_name,
                            product_title=prod_title or a.get("product_title", "Item"),
                            product_url=p_url,
                            product_image=p_img,
                            price=p_price,
                            reply_to=reply_to,
                        )
                        repo.mark_restock_alert_notified(a.get("$id"))
        except Exception as e:
            print(f"webhooks: products_webhook price check error: {e!r}")
    return PlainTextResponse("ok")


@router.post("/checkouts/create")
@router.post("/checkouts/update")
async def checkouts_webhook(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop = request.headers.get("X-Shopify-Shop-Domain") or ""
    try:
        payload = json.loads(body or b"{}")
        email = (payload.get("email") or "").strip().lower()
        if shop and email and not payload.get("completed_at"):
            cust = payload.get("customer") or {}
            cname = f"{cust.get('first_name', '')} {cust.get('last_name', '')}".strip()
            currency = payload.get("currency") or "INR"
            curr_sym = "₹" if currency == "INR" else ("$" if currency == "USD" else f"{currency} ")
            items = []
            for it in payload.get("line_items", []):
                raw_p = it.get("price") or 0.0
                try:
                    p_formatted = f"{curr_sym}{float(raw_p):.2f}"
                except Exception:
                    p_formatted = f"{curr_sym}{raw_p}"

                img_url = (
                    it.get("image_url")
                    or (it.get("image") or {}).get("src")
                    or (it.get("featured_image") or {}).get("url")
                    or ""
                )
                items.append({
                    "title": it.get("title") or it.get("name") or "Product",
                    "quantity": it.get("quantity") or 1,
                    "price": p_formatted,
                    "image": img_url,
                })

            checkout_url = payload.get("abandoned_checkout_url") or payload.get("web_url") or f"https://{shop}/checkout"
            raw_tot = payload.get("total_price") or ""
            try:
                total = f"{curr_sym}{float(raw_tot):.2f}"
            except Exception:
                total = f"{curr_sym}{raw_tot}"

            repo.save_abandoned_checkout(
                store_id=shop,
                shop_domain=shop,
                customer_email=email,
                customer_name=cname,
                cart_items=items,
                total_price=total,
                checkout_url=checkout_url,
            )
    except Exception as e:
        print(f"webhooks: checkouts_webhook error: {e!r}")
    return PlainTextResponse("ok")


@router.post("/orders/create")
@router.post("/orders/updated")
async def orders_webhook(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop = request.headers.get("X-Shopify-Shop-Domain") or ""
    try:
        payload = json.loads(body or b"{}")
        cust = payload.get("customer") or {}
        cid = str(cust.get("id") or "").strip()
        email = (cust.get("email") or payload.get("email") or "").strip().lower()
        if shop and (cid or email):
            # Fetch existing profile to append order
            existing = await customer_profiles.get_profile(shop, customer_id=cid, email=email) or {}
            recent_orders = existing.get("recent_orders") or []
            if isinstance(recent_orders, str):
                try:
                    recent_orders = json.loads(recent_orders)
                except Exception:
                    recent_orders = []

            ord_num = str(payload.get("order_number") or payload.get("name") or "").lstrip("#")
            items = [{"name": it.get("name") or it.get("title"), "quantity": it.get("quantity")} for it in payload.get("line_items", [])]
            total_price = str(payload.get("total_price") or "0.00")
            curr = str(payload.get("currency") or "INR")

            # Update or prepend order
            new_order = {
                "order_number": ord_num,
                "order_id": str(payload.get("id") or ""),
                "created_at": payload.get("created_at") or "",
                "fulfillment_status": str(payload.get("fulfillment_status") or "unfulfilled"),
                "financial_status": str(payload.get("financial_status") or "paid"),
                "total_price": total_price,
                "currency": curr,
                "items": items,
            }
            # Remove duplicate order if already in list
            recent_orders = [o for o in recent_orders if str(o.get("order_number")) != ord_num]
            recent_orders.insert(0, new_order)
            recent_orders = recent_orders[:25]

            orders_count = int(existing.get("order_count") or 0) + 1
            await customer_profiles.save_customer_profile(
                shop=shop,
                customer_id=cid or None,
                email=email or None,
                first_name=cust.get("first_name"),
                last_name=cust.get("last_name"),
                phone=cust.get("phone"),
                order_count=orders_count,
                recent_orders=recent_orders,
                currency=curr,
            )
            if email:
                repo.mark_abandoned_checkout_recovered(shop, email)
        if shop and payload:
            try:
                import customer_order_vault
                await customer_order_vault.sync_from_shopify_order(shop, payload)
            except Exception as vault_err:
                print(f"webhooks: vault order sync error: {vault_err!r}")
    except Exception as e:
        print(f"webhooks: orders_webhook sync error: {e!r}")
    return PlainTextResponse("ok")


@router.post("/customers/update")
async def customers_update_webhook(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop = request.headers.get("X-Shopify-Shop-Domain") or ""
    try:
        payload = json.loads(body or b"{}")
        cid = str(payload.get("id") or "").strip()
        email = (payload.get("email") or "").strip().lower()
        if shop and (cid or email):
            def_addr = payload.get("default_address") or {}
            addr_str = ", ".join(filter(None, [def_addr.get("address1"), def_addr.get("city"), def_addr.get("province"), def_addr.get("country"), def_addr.get("zip")]))
            await customer_profiles.save_customer_profile(
                shop=shop,
                customer_id=cid or None,
                email=email or None,
                first_name=payload.get("first_name"),
                last_name=payload.get("last_name"),
                phone=payload.get("phone"),
                order_count=payload.get("orders_count"),
                total_spent=payload.get("total_spent"),
                tags=payload.get("tags"),
                currency=payload.get("currency"),
                addresses=addr_str,
            )
            try:
                import customer_order_vault
                await customer_order_vault.save_customer_order_profile(
                    shop=shop,
                    customer_id=cid or None,
                    email=email or None,
                    details={
                        "first_name": payload.get("first_name") or "",
                        "last_name": payload.get("last_name") or "",
                        "phone": payload.get("phone") or def_addr.get("phone") or "",
                        "shipping_address": def_addr if def_addr.get("address1") else None,
                    },
                )
            except Exception as vault_err:
                print(f"webhooks: vault customer sync error: {vault_err!r}")
    except Exception as e:
        print(f"webhooks: customers_update_webhook sync error: {e!r}")
    return PlainTextResponse("ok")


@router.post("/inventory_levels/update")
@router.post("/inventory_items/update")
async def inventory_webhook(request: Request):
    body = await _verify(request)
    if body is None:
        return PlainTextResponse("Invalid HMAC", status_code=401)
    shop = request.headers.get("X-Shopify-Shop-Domain")
    if shop:
        import behavioral_recommender
        import email_utils
        behavioral_recommender.invalidate_catalog_cache(shop)
        try:
            payload = json.loads(body or b"{}")
            # If inventory was reduced to 0 or less, this is a sale/depletion, not a restock
            avail_qty = payload.get("available")
            if avail_qty is not None:
                try:
                    if int(avail_qty) <= 0:
                        return PlainTextResponse("ok")
                except (ValueError, TypeError):
                    pass

            reply_to = repo.get_store_owner_email(shop)
            store_name = repo.get_store_display_name(shop)
            alerts = repo.list_restock_alerts(store_id=shop, status="active")
            for a in alerts:
                p_title = a.get("product_title") or "Item"
                p_url = a.get("product_url") or (f"https://{shop}/products/{a.get('product_handle')}" if a.get("product_handle") else f"https://{shop}")
                p_img = a.get("product_image", "")
                p_price = a.get("price") or a.get("target_price") or ""
                email_utils.send_restock_notification_email(
                    to_email=a["customer_email"],
                    store_name=store_name,
                    product_title=p_title,
                    product_url=p_url,
                    product_image=p_img,
                    price=p_price,
                    reply_to=reply_to,
                )
                repo.mark_restock_alert_notified(a.get("$id"))

            insts = repo.list_standing_instructions(store_id=shop, instruction_type="auto_add_restock", status="active")
            for inst in insts:
                p_title = inst.get("product_title") or "Item"
                p_url = inst.get("product_url") or (f"https://{shop}/products/{inst.get('product_handle')}" if inst.get("product_handle") else f"https://{shop}")
                p_img = inst.get("product_image", "")
                p_price = inst.get("price") or ""
                email_utils.send_restock_notification_email(
                    to_email=inst["customer_email"],
                    store_name=store_name,
                    product_title=p_title,
                    product_url=p_url,
                    product_image=p_img,
                    price=p_price,
                    reply_to=reply_to,
                )
                repo.mark_standing_instruction_triggered(inst.get("$id"))
        except Exception as e:
            print(f"webhooks: inventory_webhook check error: {e!r}")
    return PlainTextResponse("ok")
