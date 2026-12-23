from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from functools import lru_cache
from hashlib import sha256
import hmac
import logging
from os import getpid
from pathlib import Path
import secrets
import smtplib
from string import ascii_uppercase
from typing import Annotated

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, BackgroundTasks, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
import jwt
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session
import stripe

from app.config import ADMIN_EMAIL, ADMIN_NAME, ADMIN_PASSWORD, AWS_REGION, JWT_SECRET, MAIL_PASSWORD, MAIL_PORT, MAIL_SERVER, MAIL_USERNAME, PUBLIC_APP_BASE_URL, S3_BUCKET, STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET, SessionLocal
from app.image_uploads import detect_order_image_type, prepare_image_upload
from app.reads import read_all, read_one, refresh
from app.dto import AdminReviewResponse, AuthResponse, CategoryCreateRequest, CategoryResponse, CategoryUpdateRequest, CheckoutConfirmRequest, CommissionCommentRequest, CommissionCommentResponse, CommissionFileResponse, CommissionOrderResponse, CommissionOrderSummaryResponse, CreatedOrderResponse, GalleryCheckoutRequest, GalleryInquiryRequest, GalleryItemImageResponse, GalleryItemResponse, GalleryReorderRequest, GallerySummary, LoginRequest, OrderQuoteResponse, OrderStatusResponse, PaginatedOrdersResponse, PaginatedReviewsResponse, QuoteRequest, QuoteItemResponse, ReviewRequest, ReviewResponse, StatusUpdateRequest, UserResponse
from app.models import ROLE_ADMIN, ROLE_CUSTOMER, STATUS_DELIVERED, STATUS_IN_PROGRESS, STATUS_INQUIRY, STATUS_ORDERED, STATUS_PAYMENT, STATUS_SHIPPED, STATUS_SUBMITTED, CommissionCategory, CommissionComment, CommissionFile, CommissionRequest, CommissionStatusType, CustomerReview, GalleryInquiry, GalleryInquiryComment, GalleryItem, GalleryItemImage, GalleryOrder, GalleryOrderComment, OrderImage, OrderQuoteItem, Role, ShippingAddressFields


router = APIRouter()
logger = logging.getLogger(__name__)
EMAILS_DIR = Path(__file__).with_name("emails")
SHIPPING_COUNTRIES = ["US", "CA", "GB", "AU", "NZ"]
SHIPPING_ADDRESS_KEYS = ("line1", "line2", "city", "state", "postal_code", "country")
ORDER_IMAGE_MAX_BYTES = 10 * 1024 * 1024
LEGACY_STATUS_QUOTED = "quoted"
LEGACY_STATUS_SUBMITTED = "submitted"
LEGACY_STATUS_IN_PROGRESS = "in_progress"
LEGACY_STATUS_SHIPPED = "shipped"


def build_admin_response() -> UserResponse:
    now = datetime.now(timezone.utc)
    return UserResponse(id=0, name=ADMIN_NAME or "Admin", email=ADMIN_EMAIL, role=ROLE_ADMIN, created_at=now, updated_at=now)


def status_name(order: CommissionRequest) -> str:
    return order.status.name


def comment_role_name(comment: CommissionComment | GalleryInquiryComment | GalleryOrderComment) -> str:
    return comment.author_role.name


def get_role_by_name(session: Session, name: str) -> Role:
    role = read_one(session, Role, "select * from roles where name = :name", {"name": name})
    if not role:
        raise HTTPException(status_code=500, detail=f"Role '{name}' is not configured.")
    return role


def get_status_by_name(session: Session, name: str) -> CommissionStatusType:
    status = read_one(session, CommissionStatusType, "select * from commission_statuses where name = :name", {"name": name})
    if not status:
        raise HTTPException(status_code=500, detail=f"Status '{name}' is not configured.")
    return status


def get_current_admin_user(_: Session, authorization: str | None) -> bool:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token.")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired token.") from exc
    if payload.get("sub") != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Admin access required.")
    return True


def try_get_current_admin_user(session: Session, authorization: str | None) -> bool:
    if not authorization:
        return False
    try:
        get_current_admin_user(session, authorization)
    except HTTPException:
        return False
    return True


@lru_cache(maxsize=1)
def _worker_s3_client(process_id: int, region: str):
    # Resolve credentials through Boto3 so role credentials can rotate.
    return boto3.Session().client("s3", region_name=region, config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=30))


def get_s3_client():
    return _worker_s3_client(getpid(), AWS_REGION)


@contextmanager
def s3_lifespan():
    # Initialize before worker threads start signing, never in the parent at import.
    client = get_s3_client() if AWS_REGION and S3_BUCKET else None
    try:
        yield
    finally:
        if client is not None:
            client.close()
            _worker_s3_client.cache_clear()


def build_presigned_s3_url(s3_key: str | None, fallback_url: str = "") -> str:
    if not s3_key or not AWS_REGION or not S3_BUCKET:
        return fallback_url
    try:
        return get_s3_client().generate_presigned_url("get_object", Params={"Bucket": S3_BUCKET, "Key": s3_key}, ExpiresIn=3600)
    except Exception as exc:
        logger.warning("image_signing_failed reason=%s", type(exc).__name__)
        return fallback_url


def send_plain_email(recipient: str, subject: str, body: str) -> bool:
    if not recipient or not MAIL_SERVER or not MAIL_USERNAME:
        return False
    message = EmailMessage()
    message["From"] = MAIL_USERNAME
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP(MAIL_SERVER, MAIL_PORT, timeout=10) as server:
        server.starttls()
        if MAIL_PASSWORD:
            server.login(MAIL_USERNAME, MAIL_PASSWORD)
        server.send_message(message)
    return True


def deliver_order_email(recipient: str, subject: str, order_number: str, template: str, *, comment_id: int | None = None, **fields: str) -> bool:
    # Background tasks receive only the values captured when the change committed.
    link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}"
    if comment_id is not None:
        link += f"#comment-{comment_id}"
    try:
        body = (EMAILS_DIR / template).read_text(encoding="utf-8").format(order_number=order_number, link=link, **fields)
        if send_plain_email(recipient, subject, body):
            return True
        reason = "missing_configuration"
    except Exception as exc:
        # A failed recipient must not prevent the remaining notifications from running.
        reason = type(exc).__name__
    logger.warning("email_failed event=%s order=%s reason=%s", template, order_number, reason, extra={"email_event": template, "order_number": order_number, "error_type": reason})
    return False


def build_gallery_summary(item: GalleryItem) -> GallerySummary:
    cover = item.images[0] if item.images else item
    key = cover.s3_key
    if key and key.startswith("gallery/full/"):
        key = key.replace("gallery/full/", "gallery/thumbs/", 1)
    return GallerySummary(id=item.id, title=item.title, description=item.description, image_url=build_presigned_s3_url(key, cover.image_url), price_cents=item.price_cents, is_sold=item.is_sold, is_published=item.is_published, display_order=item.display_order)


def build_gallery_item_response(item: GalleryItem) -> GalleryItemResponse:
    images = [
        GalleryItemImageResponse(id=image.id, image_url=build_presigned_s3_url(image.s3_key, image.image_url), display_order=image.display_order)
        for image in item.images
    ]
    if not images and (item.image_url or item.s3_key):
        images = [GalleryItemImageResponse(id=0, image_url=build_presigned_s3_url(item.s3_key, item.image_url), display_order=10)]
    return GalleryItemResponse(id=item.id, title=item.title, description=item.description, image_url=images[0].image_url if images else "", price_cents=item.price_cents, is_sold=item.is_sold, is_published=item.is_published, display_order=item.display_order, created_at=item.created_at, updated_at=item.updated_at, images=images)


@contextmanager
def pending_uploads():
    # Remove only objects written by this request if upload or DB commit fails.
    keys = []

    def put(key: str, content: bytes, content_type: str):
        try:
            get_s3_client().put_object(Bucket=S3_BUCKET, Key=key, Body=content, ContentType=content_type)
        except (BotoCoreError, ClientError) as exc:
            raise HTTPException(status_code=503, detail="Unable to upload the image. Please try again.") from exc
        keys.append(key)

    try:
        yield put
    except Exception:
        for key in keys:
            try:
                get_s3_client().delete_object(Bucket=S3_BUCKET, Key=key)
            except (BotoCoreError, ClientError) as exc:
                logger.warning("upload_cleanup_failed reason=%s", type(exc).__name__)
        raise


def upload_gallery_images(files: list[UploadFile], put) -> list[GalleryItemImage]:
    if not AWS_REGION or not S3_BUCKET:
        raise HTTPException(status_code=400, detail="S3 upload is not configured.")
    images = []
    for index, upload in enumerate(files, start=1):
        if not upload.content_type or not upload.content_type.startswith("image/"):
            raise HTTPException(status_code=400, detail="Gallery uploads must be image files.")
        content = upload.file.read(ORDER_IMAGE_MAX_BYTES + 1)
        if len(content) > ORDER_IMAGE_MAX_BYTES:
            raise HTTPException(status_code=400, detail="Each gallery image must be 10MB or smaller.")
        content, filename, content_type, thumbnail = prepare_image_upload(content, upload.filename or "image", upload.content_type)
        name = f"{secrets.token_hex(16)}/{Path(filename).name}"
        key = f"gallery/full/{name}" if thumbnail else f"gallery/small/{name}"
        put(key, content, content_type)
        if thumbnail:
            put(f"gallery/thumbs/{name}", thumbnail, "image/avif")
        images.append(GalleryItemImage(image_url="", s3_key=key, display_order=index * 10))
    return images


def sync_gallery_cover_image(item: GalleryItem) -> None:
    if item.images:
        item.image_url = item.images[0].image_url
        item.s3_key = item.images[0].s3_key
        return
    item.image_url = ""
    item.s3_key = None


def lock_gallery_item(session: Session, item_id: int) -> None:
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("select id from gallery_items where id = :id for update"), {"id": item_id})
    elif session.get_bind().dialect.name == "sqlite":
        # Acquire SQLite's write lock before checking or making a reservation.
        session.execute(text("update gallery_items set id = id where id = :id"), {"id": item_id})


def checkout_shipping_fields(checkout_session: dict) -> dict[str, str | None]:
    collected_information = checkout_session.get("collected_information") or {}
    details = collected_information.get("shipping_details") or checkout_session.get("shipping_details") or {}
    address = details.get("address") or {}
    if not address:
        return {}
    return {"shipping_name": details.get("name"), **{f"shipping_{key}": address.get(key) for key in SHIPPING_ADDRESS_KEYS}}


def admin_shipping_fields(order: ShippingAddressFields, viewer_is_admin: bool) -> dict[str, str | None]:
    if not viewer_is_admin:
        return {}
    return {"shipping_name": order.shipping_name, **{f"shipping_{key}": getattr(order, f"shipping_{key}") for key in SHIPPING_ADDRESS_KEYS}}


def mark_gallery_order_paid(session: Session, order: GalleryOrder | GalleryInquiry, checkout_session: dict) -> None:
    customer_details = checkout_session.get("customer_details") or {}
    shipping = checkout_shipping_fields(checkout_session)
    order.status_id = get_status_by_name(session, STATUS_ORDERED).id
    order.is_paid = True
    order.customer_name = customer_details.get("name") or shipping.get("shipping_name") or "Customer"
    order.customer_email = customer_details.get("email") or checkout_session.get("customer_email") or order.customer_email
    for field, value in shipping.items():
        setattr(order, field, value)
    item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": order.gallery_item_id}) if order.gallery_item_id else None
    if item:
        item.price_cents = None
        item.is_sold = True
    if item and item.reserved_checkout_session_id == order.stripe_checkout_session_id:
        item.reservation_expires_at = None
        item.reserved_checkout_session_id = None
    if mark_review_discount_redeemed(session, checkout_session, order.order_number):
        order.applied_review_discount_cents = checkout_discount_cents(checkout_session)


def complete_gallery_payment(session: Session, order: GalleryOrder | GalleryInquiry, checkout_session: dict, background_tasks: BackgroundTasks) -> None:
    checkout_id = checkout_session["id"]
    if order.stripe_checkout_session_id not in (None, checkout_id):
        raise HTTPException(status_code=409, detail="Another checkout already belongs to this order.")
    if order.is_paid:
        reconcile_paid_order_review_discount(session, order, checkout_session)
        return

    if order.gallery_item_id:
        lock_gallery_item(session, order.gallery_item_id)

    model = type(order)
    result = session.execute(
        update(model.__table__)
        .where(model.id == order.id, model.is_paid.is_(False))
        .values(is_paid=True, stripe_checkout_session_id=checkout_id)
    )
    if result.rowcount != 1:
        refresh(session, order)
        if order.stripe_checkout_session_id != checkout_id:
            raise HTTPException(status_code=409, detail="Another checkout already belongs to this order.")
        reconcile_paid_order_review_discount(session, order, checkout_session)
        return

    order.stripe_checkout_session_id = checkout_id
    if isinstance(order, GalleryInquiry):
        order.amount_cents = gallery_checkout_amount(checkout_session)
    mark_gallery_order_paid(session, order, checkout_session)
    session.commit()
    background_tasks.add_task(deliver_order_email, ADMIN_EMAIL, f"Payment received for gallery order {order.order_number}", order.order_number, "order_paid_admin.txt", customer_name=order.customer_name, order_kind="gallery")
    if order.customer_email:
        background_tasks.add_task(deliver_order_email, order.customer_email, f"Your gallery order {order.order_number}", order.order_number, "gallery_order.txt")
    refresh(session, order)


def build_category_response(category: CommissionCategory) -> CategoryResponse:
    return CategoryResponse(id=category.id, name=category.name, is_archived=category.is_archived, created_at=category.created_at, updated_at=category.updated_at)


def build_review_response(review: CustomerReview) -> ReviewResponse:
    return ReviewResponse(id=review.id, rating=review.rating, body=review.body, discount_awarded=review.discount_awarded, discount_code=review.discount_code, created_at=review.created_at, updated_at=review.updated_at)


def get_review_for_order(session: Session, order_number: str) -> CustomerReview | None:
    return read_one(session, CustomerReview, "select * from customer_reviews where order_number = :order_number", {"order_number": order_number})


def normalize_customer_email(value: str) -> str:
    return value.strip().lower()


def review_discount_eligible(session: Session, customer_email: str) -> bool:
    return bool(customer_email) and session.scalar(text("select 1 from customer_reviews where customer_email = :email limit 1"), {"email": customer_email}) is None


def available_review_promotion_code(session: Session, customer_email: str) -> str | None:
    if not customer_email:
        return None
    review = read_one(session, CustomerReview, "select * from customer_reviews where customer_email = :customer_email and discount_awarded = true and discount_redeemed_at is null and stripe_promotion_code_id is not null order by created_at asc limit 1", {"customer_email": normalize_customer_email(customer_email)})
    return review.stripe_promotion_code_id if review else None


def checkout_promotion_code_id(checkout_session: dict) -> str | None:
    breakdown = (checkout_session.get("total_details") or {}).get("breakdown") or {}
    discounts = checkout_session.get("discounts") or []
    for discount in [*discounts, *(entry.get("discount") for entry in breakdown.get("discounts") or [])]:
        if not isinstance(discount, dict):
            continue
        promotion_code = discount.get("promotion_code")
        if isinstance(promotion_code, dict):
            promotion_code = promotion_code.get("id")
        if promotion_code:
            return promotion_code
    return None


def checkout_discount_cents(checkout_session: dict) -> int:
    return int((checkout_session.get("total_details") or {}).get("amount_discount") or 0)


def mark_review_discount_redeemed(session: Session, checkout_session: dict, order_number: str) -> bool:
    promotion_code_id = checkout_promotion_code_id(checkout_session)
    if not promotion_code_id and checkout_discount_cents(checkout_session) and not checkout_session["total_details"].get("breakdown"):
        try:
            expanded_checkout = stripe.checkout.Session.retrieve(checkout_session["id"], expand=["total_details.breakdown"])
        except stripe.StripeError as exc:
            raise HTTPException(status_code=503, detail="Unable to verify the checkout discount. Please retry payment confirmation.") from exc
        promotion_code_id = checkout_promotion_code_id(expanded_checkout)
    if not promotion_code_id:
        return False
    result = session.execute(
        update(CustomerReview.__table__)
        .where(CustomerReview.stripe_promotion_code_id == promotion_code_id, CustomerReview.discount_redeemed_at.is_(None))
        .values(discount_redeemed_order_number=order_number, discount_redeemed_at=datetime.now(timezone.utc))
    )
    return result.rowcount == 1


def reconcile_paid_order_review_discount(session: Session, order: CommissionRequest | GalleryOrder | GalleryInquiry, checkout_session: dict) -> None:
    if order.stripe_checkout_session_id == checkout_session["id"] and mark_review_discount_redeemed(session, checkout_session, order.order_number):
        order.applied_review_discount_cents = checkout_discount_cents(checkout_session)
        session.commit()


def create_checkout_session(*, success_url: str, cancel_url: str, customer_email: str | None, amount_cents: int, product_name: str, metadata: dict[str, str], require_billing_address: bool = False, promotion_code_id: str | None = None) -> stripe.checkout.Session:
    checkout_payload: dict[str, object] = {
        "mode": "payment",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "payment_method_types": ["card"],
        "wallet_options": {"link": {"display": "never"}},
        "shipping_address_collection": {"allowed_countries": SHIPPING_COUNTRIES},
        "line_items": [{"quantity": 1, "price_data": {"currency": "usd", "unit_amount": amount_cents, "product_data": {"name": product_name}}}],
        "metadata": metadata,
    }
    if promotion_code_id:
        checkout_payload["discounts"] = [{"promotion_code": promotion_code_id}]
    else:
        checkout_payload["allow_promotion_codes"] = True
    if require_billing_address:
        checkout_payload["billing_address_collection"] = "required"
    if customer_email:
        checkout_payload["customer_email"] = customer_email
    try:
        return stripe.checkout.Session.create(**checkout_payload)
    except stripe.InvalidRequestError as exc:
        message = exc.user_message or ""
        coupon_expired = exc.code == "coupon_expired" or (message.startswith("Coupon ") and message.endswith(" is expired and cannot be applied."))
        if not promotion_code_id or not coupon_expired:
            raise
        logger.info("Review coupon expired while starting checkout for %s", metadata["order_number"])
        checkout_payload.pop("discounts")
        checkout_payload["allow_promotion_codes"] = True
    return stripe.checkout.Session.create(**checkout_payload)


def create_review_reward(session: Session, review: CustomerReview) -> None:
    coupon = None
    for _ in range(10):
        code = "".join(secrets.choice(ascii_uppercase) for _ in range(5))
        if code.startswith("KYRA"):
            continue
        existing = session.scalar(text("select id from customer_reviews where discount_code = :code"), {"code": code})
        if existing is not None:
            continue
        if coupon is None:
            coupon = stripe.Coupon.create(percent_off=10, duration="once", max_redemptions=1, name="10% review reward")
        try:
            promotion_code = stripe.PromotionCode.create(
                coupon=coupon.id,
                code=code,
                max_redemptions=1,
                metadata={"review_id": str(review.id), "order_number": review.order_number},
            )
        except stripe.InvalidRequestError as exc:
            if exc.code == "resource_already_exists" and exc.param in (None, "code"):
                continue
            if exc.param == "code" and stripe.PromotionCode.list(code=code, active=True, limit=1).data:
                continue
            raise
        review.discount_code = promotion_code.code
        review.stripe_promotion_code_id = promotion_code.id
        return
    raise HTTPException(status_code=503, detail="Unable to generate a unique review reward code. Please try again.")


def create_gallery_order(session: Session, *, order_number: str, item: GalleryItem, customer_email: str, checkout_session_id: str, amount_cents: int) -> GalleryOrder:
    payment_status = get_status_by_name(session, STATUS_PAYMENT)
    order = GalleryOrder(order_number=order_number, gallery_item_id=item.id, item_title=item.title, item_image_url=item.image_url, amount_cents=amount_cents, status_id=payment_status.id, is_paid=False, customer_name="Customer", customer_email=customer_email, stripe_checkout_session_id=checkout_session_id)
    session.add(order)
    return order


def gallery_checkout_amount(checkout_session: dict) -> int:
    metadata = checkout_session.get("metadata") or {}
    try:
        return int(metadata.get("amount_cents") or checkout_session.get("amount_subtotal") or checkout_session.get("amount_total"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=503, detail="Unable to determine the amount for this paid gallery order. Please retry payment confirmation.")


def get_or_create_paid_gallery_order(session: Session, checkout_session: dict) -> GalleryOrder | GalleryInquiry:
    checkout_session_id = checkout_session.get("id")
    metadata = checkout_session.get("metadata") or {}
    order_number = metadata.get("order_number")
    if not checkout_session_id or not order_number:
        raise HTTPException(status_code=503, detail="Unable to create the paid gallery order. Please retry payment confirmation.")
    order_number = normalize_order_number(order_number)
    if metadata.get("order_kind") == "gallery_inquiry":
        inquiry = get_gallery_inquiry_or_404(session, order_number)
        if inquiry.gallery_item_id is None or str(inquiry.gallery_item_id) != metadata.get("gallery_item_id"):
            raise HTTPException(status_code=400, detail="Checkout session does not match the artwork.")
        return inquiry

    order = read_one(session, GalleryOrder, "select * from gallery_orders where stripe_checkout_session_id = :stripe_checkout_session_id", {"stripe_checkout_session_id": checkout_session_id})
    if order:
        return order

    try:
        gallery_item_id = int(metadata.get("gallery_item_id"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=503, detail="Unable to find the gallery item for this paid order. Please retry payment confirmation.")
    lock_gallery_item(session, gallery_item_id)
    item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": gallery_item_id})
    if not item:
        raise HTTPException(status_code=503, detail="Unable to find the gallery item for this paid order. Please retry payment confirmation.")

    order = read_one(session, GalleryOrder, "select * from gallery_orders where stripe_checkout_session_id = :stripe_checkout_session_id", {"stripe_checkout_session_id": checkout_session_id})
    if order:
        return order

    customer_details = checkout_session.get("customer_details") or {}
    order = create_gallery_order(
        session,
        order_number=order_number,
        item=item,
        customer_email=customer_details.get("email") or checkout_session.get("customer_email") or "",
        checkout_session_id=checkout_session_id,
        amount_cents=gallery_checkout_amount(checkout_session),
    )
    session.flush()
    return order


def settle_previous_gallery_checkout(session: Session, checkout_session: dict, background_tasks: BackgroundTasks) -> JSONResponse:
    order = get_or_create_paid_gallery_order(session, checkout_session)
    complete_gallery_payment(session, order, checkout_session, background_tasks)
    # Raising HTTPException here would discard the just-committed sale's notifications.
    return JSONResponse({"detail": "This artwork has just been sold. Please refresh the gallery."}, status_code=409, background=background_tasks)


def gallery_checkout_resume_key(payload: GalleryCheckoutRequest | None, scope: str) -> str | None:
    if payload and payload.resume_token:
        return sha256(f"{scope}:{payload.resume_token}".encode()).hexdigest()
    return None


def get_gallery_item_for_checkout(session: Session, item_id: int, resume_key: str | None, background_tasks: BackgroundTasks) -> GalleryItem | dict[str, str] | JSONResponse:
    lock_gallery_item(session, item_id)
    item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id})
    if not item or not item.is_published:
        raise HTTPException(status_code=404, detail="Gallery item not found.")
    if item.is_sold or not item.price_cents:
        raise HTTPException(status_code=409, detail="This artwork is no longer available to buy.")
    expires_at = item.reservation_expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    reserved = expires_at is not None and expires_at > datetime.now(timezone.utc)
    previous_id = item.reserved_checkout_session_id
    reserved_error = HTTPException(status_code=409, detail="This artwork is temporarily reserved while another customer checks out. Please check back in 30 minutes if it’s still available.")
    if reserved and not (resume_key and previous_id):
        raise reserved_error
    if previous_id:
        try:
            previous_checkout = stripe.checkout.Session.retrieve(previous_id)
        except stripe.StripeError as exc:
            raise HTTPException(status_code=503, detail="Unable to confirm the previous checkout. Please try again shortly.") from exc
        if previous_checkout.get("status") == "open" and previous_checkout.get("payment_status") != "paid":
            if reserved:
                stored_key = (previous_checkout.get("metadata") or {}).get("resume_key")
                if resume_key and stored_key and hmac.compare_digest(resume_key, stored_key) and previous_checkout.get("url"):
                    return {"url": previous_checkout["url"]}
                raise reserved_error
            try:
                previous_checkout = stripe.checkout.Session.expire(previous_id)
            except stripe.StripeError as exc:
                try:
                    previous_checkout = stripe.checkout.Session.retrieve(previous_id)
                except stripe.StripeError:
                    raise HTTPException(status_code=503, detail="Unable to confirm the previous checkout. Please try again shortly.") from exc
        if previous_checkout.get("payment_status") == "paid":
            return settle_previous_gallery_checkout(session, previous_checkout, background_tasks)
        if previous_checkout.get("status") == "complete":
            raise HTTPException(status_code=409, detail="Payment for this artwork is still processing. Please check back shortly.")
        if previous_checkout.get("status") != "expired":
            raise HTTPException(status_code=503, detail="Unable to close the previous checkout. Please try again shortly.")
        item.reservation_expires_at = None
        item.reserved_checkout_session_id = None
    return item


def begin_gallery_checkout(session: Session, *, item: GalleryItem, customer_email: str, success_url: str, cancel_url: str, metadata: dict[str, str], amount_cents: int | None = None, promotion_code_id: str | None = None, resume_key: str | None = None) -> stripe.checkout.Session:
    checkout_amount_cents = amount_cents if amount_cents is not None else item.price_cents
    checkout_metadata = {**metadata, "amount_cents": str(checkout_amount_cents)}
    if resume_key:
        checkout_metadata["resume_key"] = resume_key
    checkout = create_checkout_session(success_url=success_url, cancel_url=cancel_url, customer_email=customer_email or None, amount_cents=checkout_amount_cents, product_name=item.title, metadata=checkout_metadata, require_billing_address=True, promotion_code_id=promotion_code_id)
    item.reservation_expires_at = datetime.now(timezone.utc) + timedelta(minutes=30)
    item.reserved_checkout_session_id = checkout.id
    try:
        session.commit()
    except Exception:
        session.rollback()
        try:
            stripe.checkout.Session.expire(checkout.id)
        except Exception:
            pass
        raise
    return checkout


COMMENT_TABLES = {
    "commission": (CommissionComment, "commission_request_id"),
    "gallery": (GalleryOrderComment, "gallery_order_id"),
    "gallery_inquiry": (GalleryInquiryComment, "gallery_inquiry_id"),
}


def get_comment_thread(session: Session, order_number: str):
    # Comments only need the parent ID, notification address and payment gate.
    order = session.execute(text("""
        select id, order_number, customer_email, 'commission' as kind, true as can_comment
        from commission_requests where order_number = :number
        union all
        select id, order_number, customer_email, 'gallery', is_paid
        from gallery_orders where order_number = :number
        union all
        select id, order_number, customer_email, 'gallery_inquiry', true
        from gallery_inquiries where order_number = :number
        limit 1
    """), {"number": normalize_order_number(order_number)}).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    return order, *COMMENT_TABLES[order.kind]


def build_comment_response_for_order(comment: CommissionComment | GalleryInquiryComment | GalleryOrderComment) -> CommissionCommentResponse:
    return CommissionCommentResponse(id=comment.id, author_role=comment_role_name(comment), body=comment.body, email_sent_at=comment.email_sent_at, email_error=comment.email_error, created_at=comment.created_at, updated_at=comment.updated_at)


def load_quote_items(session: Session, order_number: str) -> list[QuoteItemResponse]:
    items = read_all(session, OrderQuoteItem, "select * from order_quote_items where order_number = :order_number order by display_order asc, id asc", {"order_number": order_number})
    return [QuoteItemResponse(id=item.id, label=item.label, amount_cents=item.amount_cents, display_order=item.display_order) for item in items]


def parse_quote_items(payload: QuoteRequest) -> list[tuple[str, int]]:
    if payload.items:
        parsed_items: list[tuple[str, int]] = []
        for item in payload.items:
            label = item.label.strip()
            if not label:
                raise HTTPException(status_code=400, detail="Each quote item needs a label.")
            try:
                amount = Decimal(item.amount).quantize(Decimal("0.01"))
            except InvalidOperation as exc:
                raise HTTPException(status_code=400, detail="Quote item amounts must be valid dollar amounts.") from exc
            if amount < 0:
                raise HTTPException(status_code=400, detail="Quote item amounts cannot be negative.")
            parsed_items.append((label, int(amount * 100)))
        if sum(amount for _, amount in parsed_items) <= 0:
            raise HTTPException(status_code=400, detail="Quote total must be greater than zero.")
        return parsed_items
    if payload.quote_amount is None:
        raise HTTPException(status_code=400, detail="At least one quote item is required.")
    try:
        amount = Decimal(payload.quote_amount).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise HTTPException(status_code=400, detail="Quote amount must be a valid dollar amount.") from exc
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Quote amount must be greater than zero.")
    return [("Quote", int(amount * 100))]


def save_quote_items(session: Session, order_number: str, items: list[tuple[str, int]]) -> int:
    session.execute(text("delete from order_quote_items where order_number = :order_number"), {"order_number": order_number})
    for index, (label, amount_cents) in enumerate(items):
        session.add(OrderQuoteItem(order_number=order_number, label=label, amount_cents=amount_cents, display_order=(index + 1) * 10))
    return sum(amount_cents for _, amount_cents in items)


def build_order_file_response(file: CommissionFile | OrderImage) -> CommissionFileResponse:
    # Keep new attachment IDs distinct from existing reference and gallery cover IDs.
    file_id = -file.id if isinstance(file, OrderImage) else file.id
    return CommissionFileResponse(id=file_id, file_name=file.file_name, file_url=build_presigned_s3_url(file.s3_key), content_type=file.content_type, size_bytes=file.size_bytes, created_at=file.created_at)


def load_added_order_images(session: Session, order_number: str) -> list[CommissionFileResponse]:
    images = read_all(session, OrderImage, "select * from order_images where order_number = :order_number order by id asc", {"order_number": order_number})
    return [build_order_file_response(image) for image in images]


def build_order_response_for_request(session: Session, order: CommissionRequest, viewer_is_admin: bool) -> CommissionOrderResponse:
    category_ids = [order.category_id] if order.category_id else []
    categories = read_all(session, CommissionCategory, "select * from commission_categories where id in :ids", {"ids": category_ids}) if category_ids else []
    files = read_all(session, CommissionFile, "select * from commission_files where commission_request_id = :commission_request_id order by created_at asc, id asc", {"commission_request_id": order.id})
    category_by_id = {category.id: category for category in categories}
    category_name = category_by_id[order.category_id].name if order.category_id and order.category_id in category_by_id else order.custom_category_name or "Custom"
    response_files = [build_order_file_response(file) for file in files]
    response_files.extend(load_added_order_images(session, order.order_number))
    review = get_review_for_order(session, order.order_number)
    can_leave_review = (not viewer_is_admin) and status_name(order) == STATUS_DELIVERED and review is None
    discount_eligible = can_leave_review and review_discount_eligible(session, order.customer_email)
    payable_amount_cents = order.quote_amount_cents
    review_discount_available = not viewer_is_admin and status_name(order) in {STATUS_PAYMENT, LEGACY_STATUS_QUOTED} and bool(available_review_promotion_code(session, order.customer_email))
    if order.quote_amount_cents is not None:
        if order.applied_review_discount_cents:
            payable_amount_cents = max(order.quote_amount_cents - order.applied_review_discount_cents, 0)
    return CommissionOrderResponse(order_kind="commission", order_number=order.order_number, customer_name=order.customer_name, customer_email=order.customer_email, customer_phone=order.customer_phone, gallery_item_id=None, category_name=category_name, category_id=order.category_id, custom_category_name=order.custom_category_name, instructions=order.instructions, medium=order.medium, size=order.size, status=status_name(order), quote_amount_cents=order.quote_amount_cents, payable_amount_cents=payable_amount_cents, applied_review_discount_cents=order.applied_review_discount_cents, payment_pending=False, tracking_link=order.tracking_link, quote_items=load_quote_items(session, order.order_number), created_at=order.created_at, updated_at=order.updated_at, viewer_is_admin=viewer_is_admin, files=response_files, review=build_review_response(review) if review else None, can_leave_review=can_leave_review, review_discount_eligible=discount_eligible, review_discount_available=review_discount_available, **admin_shipping_fields(order, viewer_is_admin))


def gallery_order_cover(session: Session, order: GalleryOrder | GalleryInquiry) -> tuple[CommissionFileResponse | None, bool]:
    item = session.execute(text("""
        select i.is_sold, case when g.id is null then i.s3_key else g.s3_key end as s3_key,
               coalesce(g.image_url, i.image_url) as image_url
        from gallery_items i left join gallery_item_images g on g.gallery_item_id = i.id
        where i.id = :id order by g.display_order, g.id limit 1
    """), {"id": order.gallery_item_id}).first()
    url = build_presigned_s3_url(item.s3_key, item.image_url or order.item_image_url) if item else order.item_image_url
    cover = CommissionFileResponse(id=order.id, file_name=order.item_title, file_url=url, content_type="image/*", size_bytes=0, created_at=order.created_at) if url else None
    return cover, bool(item and item.is_sold)


def build_gallery_order_response(session: Session, order: GalleryOrder | GalleryInquiry, viewer_is_admin: bool) -> CommissionOrderResponse:
    from_inquiry = isinstance(order, GalleryInquiry)
    open_inquiry = from_inquiry and not order.is_paid
    cover, sold = gallery_order_cover(session, order)
    status = order.status.name if order.status else (STATUS_INQUIRY if open_inquiry else STATUS_ORDERED if order.is_paid else STATUS_PAYMENT)
    response_files = [cover] if cover else []
    response_files.extend(load_added_order_images(session, order.order_number))
    review = get_review_for_order(session, order.order_number) if not open_inquiry else None
    can_leave_review = (not viewer_is_admin) and order.is_paid and status == STATUS_DELIVERED and review is None
    discount_eligible = can_leave_review and review_discount_eligible(session, order.customer_email)
    payable_amount_cents = max(order.amount_cents - order.applied_review_discount_cents, 0) if order.amount_cents is not None else None
    return CommissionOrderResponse(
        order_kind="gallery_inquiry" if open_inquiry else "gallery",
        order_number=order.order_number, customer_name=order.customer_name, customer_email=order.customer_email, customer_phone="",
        gallery_item_id=order.gallery_item_id, category_name=order.item_title, category_id=None, custom_category_name=None,
        instructions="", medium="", size="", status=status, quote_amount_cents=order.amount_cents,
        payable_amount_cents=payable_amount_cents, applied_review_discount_cents=order.applied_review_discount_cents,
        purchased_by_another_buyer=open_inquiry and sold,
        payment_pending=not order.is_paid and not open_inquiry, tracking_link=order.tracking_link,
        quote_items=load_quote_items(session, order.order_number), created_at=order.created_at, updated_at=order.updated_at,
        viewer_is_admin=viewer_is_admin, files=response_files,
        review=build_review_response(review) if review else None, can_leave_review=can_leave_review,
        review_discount_eligible=discount_eligible, review_discount_available=False,
        **admin_shipping_fields(order, viewer_is_admin),
    )


def send_order_status_email(recipient: str, order_number: str, status: str, review_discount_offer: bool = False) -> None:
    if status == STATUS_DELIVERED:
        template = "order_delivered_review_discount.txt" if review_discount_offer else "order_delivered_review.txt"
        deliver_order_email(recipient, f"Order {order_number} delivered", order_number, template)
    else:
        deliver_order_email(recipient, f"Order {order_number} status update", order_number, "order_status_update.txt", status=status)


def deliver_comment_email(comment_kind: str, comment_id: int, recipient: str, order_number: str) -> None:
    sent = deliver_order_email(recipient, f"Comment update for order {order_number}", order_number, "comment_update.txt", comment_id=comment_id)
    model, _ = COMMENT_TABLES[comment_kind]
    with SessionLocal.begin() as session:
        session.execute(update(model).where(model.id == comment_id).values(
            updated_at=model.updated_at, email_sent_at=datetime.now(timezone.utc) if sent else None,
            email_error=None if sent else "Email failed to send.",
        ))


def get_order_or_404(session: Session, order_number: str) -> CommissionRequest:
    order_number = normalize_order_number(order_number)
    order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")
    return order


def get_gallery_inquiry_or_404(session: Session, order_number: str) -> GalleryInquiry:
    order_number = normalize_order_number(order_number)
    inquiry = read_one(session, GalleryInquiry, "select * from gallery_inquiries where order_number = :order_number", {"order_number": order_number})
    if not inquiry:
        raise HTTPException(status_code=404, detail="Order not found.")
    return inquiry


def complete_commission_payment(session: Session, order: CommissionRequest, checkout_session: dict, background_tasks: BackgroundTasks) -> None:
    checkout_session_id = checkout_session["id"]
    if order.stripe_checkout_session_id:
        reconcile_paid_order_review_discount(session, order, checkout_session)
        return
    if status_name(order) not in {STATUS_PAYMENT, LEGACY_STATUS_QUOTED}:
        return

    result = session.execute(
        update(CommissionRequest.__table__)
        .where(
            CommissionRequest.id == order.id,
            CommissionRequest.stripe_checkout_session_id.is_(None),
            CommissionRequest.status_id == order.status_id,
        )
        .values(
            status_id=get_status_by_name(session, STATUS_IN_PROGRESS).id,
            stripe_checkout_session_id=checkout_session_id,
            applied_review_discount_cents=checkout_discount_cents(checkout_session),
            **checkout_shipping_fields(checkout_session),
        )
    )
    if result.rowcount != 1:
        refresh(session, order)
        reconcile_paid_order_review_discount(session, order, checkout_session)
        return

    mark_review_discount_redeemed(session, checkout_session, order.order_number)
    session.commit()
    background_tasks.add_task(deliver_order_email, ADMIN_EMAIL, f"Payment received for commission order {order.order_number}", order.order_number, "order_paid_admin.txt", customer_name=order.customer_name, order_kind="commission")
    refresh(session, order)


def get_reviewable_order(session: Session, order_number: str) -> tuple[CommissionRequest | GalleryOrder | GalleryInquiry, str, str]:
    order = get_order_record(session, order_number)
    if isinstance(order, GalleryInquiry) and not order.is_paid:
        raise HTTPException(status_code=400, detail="Gallery inquiries cannot be reviewed.")
    commission = isinstance(order, CommissionRequest)
    if not order.status or order.status.name != STATUS_DELIVERED or (not commission and not order.is_paid):
        raise HTTPException(status_code=400, detail="This order is not ready for review.")
    return order, "commission" if commission else "gallery", order.customer_email


def normalize_order_number(order_number: str) -> str:
    # Match the SQL migration so existing order links and Stripe metadata keep working.
    if len(order_number) == 6 and order_number.isascii() and order_number.isdigit():
        return f"KC-{order_number.zfill(9)}"
    return order_number


def generate_order_number(session: Session) -> str:
    for _ in range(20):
        digits = secrets.randbelow(900_000_000) + 100_000_000
        candidate = f"KC-{digits:09d}"
        if session.get_bind().dialect.name == "postgresql":
            # Reserve this candidate until the order is committed across all three order tables.
            session.execute(text("select pg_advisory_xact_lock(hashtext('kc-order-number'), :digits)"), {"digits": digits})
        existing_commission = session.scalar(text("select id from commission_requests where order_number = :order_number"), {"order_number": candidate})
        existing_gallery = session.scalar(text("select id from gallery_orders where order_number = :order_number"), {"order_number": candidate})
        existing_inquiry = session.scalar(text("select id from gallery_inquiries where order_number = :order_number"), {"order_number": candidate})
        if not existing_commission and not existing_gallery and not existing_inquiry:
            return candidate
    raise HTTPException(status_code=500, detail="Unable to generate a unique order number.")


def read_commission_uploads(files: list[UploadFile]) -> list[tuple[UploadFile, bytes]]:
    prepared_files: list[tuple[UploadFile, bytes]] = []
    for file in files:
        content = file.file.read(ORDER_IMAGE_MAX_BYTES + 1)
        if not file.content_type or not file.content_type.startswith("image/"):
            raise HTTPException(status_code=400, detail="Reference uploads must be image files.")
        if len(content) > ORDER_IMAGE_MAX_BYTES:
            raise HTTPException(status_code=400, detail="Each reference image must be 10MB or smaller.")
        prepared_files.append((file, content))
    return prepared_files


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/gallery", response_model=list[GallerySummary])
def list_gallery_items() -> list[GallerySummary]:
    with SessionLocal() as session:
        items = read_all(session, GalleryItem, "select * from gallery_items where is_published is true order by display_order asc, id asc", with_images=True)
        return [build_gallery_summary(item) for item in items]


def load_public_gallery_item(item_id: int) -> GalleryItem:
    with SessionLocal() as session:
        item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id}, with_images=True)
        if not item or not item.is_published:
            raise HTTPException(status_code=404, detail="Gallery item not found.")
        return item


@router.get("/gallery/{item_id}/cover", response_model=GallerySummary)
def get_gallery_cover(item_id: int) -> GallerySummary:
    return build_gallery_summary(load_public_gallery_item(item_id))


@router.get("/gallery/{item_id}", response_model=GalleryItemResponse)
def get_gallery_item(item_id: int) -> GalleryItemResponse:
    return build_gallery_item_response(load_public_gallery_item(item_id))


@router.post("/auth/login", response_model=AuthResponse)
def login(payload: LoginRequest) -> AuthResponse:
    if not ADMIN_EMAIL or not ADMIN_PASSWORD:
        raise HTTPException(status_code=500, detail="Admin login is not configured.")
    email_matches = hmac.compare_digest(payload.email.lower(), ADMIN_EMAIL.lower())
    password_matches = hmac.compare_digest(payload.password, ADMIN_PASSWORD)
    if not email_matches or not password_matches:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    token = jwt.encode({"sub": ROLE_ADMIN, "exp": datetime.now(timezone.utc) + timedelta(days=365)}, JWT_SECRET, algorithm="HS256")
    return AuthResponse(token=token, user=build_admin_response())


@router.get("/auth/validate-token", response_model=UserResponse)
def validate_token(authorization: str | None = Header(default=None)) -> UserResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        return build_admin_response()


@router.get("/profile", response_model=UserResponse)
def get_profile(authorization: str | None = Header(default=None)) -> UserResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        return build_admin_response()


@router.get("/commission-categories", response_model=list[CategoryResponse])
def list_public_categories() -> list[CategoryResponse]:
    with SessionLocal() as session:
        categories = read_all(session, CommissionCategory, "select * from commission_categories where is_archived is false order by name asc")
        return [build_category_response(category) for category in categories]


@router.get("/admin/commission-categories", response_model=list[CategoryResponse])
def list_admin_categories(authorization: str | None = Header(default=None)) -> list[CategoryResponse]:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        categories = read_all(session, CommissionCategory, "select * from commission_categories order by name asc")
        return [build_category_response(category) for category in categories]


@router.post("/admin/commission-categories", response_model=CategoryResponse)
def create_category(payload: CategoryCreateRequest, authorization: str | None = Header(default=None)) -> CategoryResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Service name is required.")
        existing = read_one(session, CommissionCategory, "select * from commission_categories where lower(name) = :lower_name", {"lower_name": name.lower()})
        if existing:
            raise HTTPException(status_code=400, detail="Service already exists.")
        category = CommissionCategory(name=name)
        session.add(category)
        session.commit()
        refresh(session, category)
        return build_category_response(category)


@router.patch("/admin/commission-categories/{category_id}", response_model=CategoryResponse)
def update_category(category_id: int, payload: CategoryUpdateRequest, authorization: str | None = Header(default=None)) -> CategoryResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        category = read_one(session, CommissionCategory, "select * from commission_categories where id = :id", {"id": category_id})
        if not category:
            raise HTTPException(status_code=404, detail="Service not found.")
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Service name is required.")
        existing = read_one(session, CommissionCategory, "select * from commission_categories where lower(name) = :lower_name and id != :id", {"lower_name": name.lower(), "id": category_id})
        if existing:
            raise HTTPException(status_code=400, detail="Service already exists.")
        category.name = name
        category.is_archived = payload.is_archived
        session.commit()
        refresh(session, category)
        return build_category_response(category)


@router.get("/admin/orders", response_model=PaginatedOrdersResponse)
def list_admin_orders(page: int = Query(default=1, ge=1), page_size: int = Query(default=6, ge=1, le=50), authorization: str | None = Header(default=None)) -> PaginatedOrdersResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        total = session.scalar(text("""
            select (select count(*) from commission_requests)
                 + (select count(*) from gallery_orders where is_paid is true)
                 + (select count(*) from gallery_inquiries)
        """))
        rows = session.execute(text("""
            select o.order_number, o.order_kind, o.customer_name, o.customer_email,
                   coalesce(c.name, nullif(o.title, ''), :custom) as category_name,
                   coalesce(s.name, o.default_status) as status, o.amount_cents, o.created_at, o.updated_at
            from (
                select order_number, 'commission' as order_kind, customer_name, customer_email,
                       category_id, custom_category_name as title, status_id, :submitted as default_status,
                       quote_amount_cents as amount_cents, created_at, updated_at
                from commission_requests
                union all
                select order_number, 'gallery', customer_name, customer_email,
                       null, item_title, status_id, :ordered, amount_cents, created_at, updated_at
                from gallery_orders where is_paid is true
                union all
                select order_number, case when is_paid then 'gallery' else 'gallery_inquiry' end, customer_name, customer_email,
                       null, item_title, status_id, :inquiry, amount_cents, created_at, updated_at
                from gallery_inquiries
                order by created_at desc, order_number desc limit :limit offset :offset
            ) o
            left join commission_categories c on c.id = o.category_id
            left join commission_statuses s on s.id = o.status_id
            order by o.created_at desc, o.order_number desc
        """), {"custom": "Custom", "submitted": STATUS_SUBMITTED, "ordered": STATUS_ORDERED, "inquiry": STATUS_INQUIRY, "limit": page_size, "offset": (page - 1) * page_size}).mappings()
        items = [CommissionOrderSummaryResponse(**row, can_open=True) for row in rows]
        return PaginatedOrdersResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/admin/reviews", response_model=PaginatedReviewsResponse)
def list_admin_reviews(page: int = Query(default=1, ge=1), page_size: int = Query(default=10, ge=1, le=50), authorization: str | None = Header(default=None)) -> PaginatedReviewsResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        total = session.execute(text("select count(*) from customer_reviews")).scalar_one()
        reviews = read_all(session, CustomerReview, "select * from customer_reviews order by created_at desc, id desc limit :limit offset :offset", {"limit": page_size, "offset": (page - 1) * page_size})
        items = [AdminReviewResponse(id=review.id, order_number=review.order_number, order_kind=review.order_kind, customer_email=review.customer_email, rating=review.rating, body=review.body, discount_awarded=review.discount_awarded, discount_code=review.discount_code, stripe_promotion_code_id=review.stripe_promotion_code_id, discount_redeemed_order_number=review.discount_redeemed_order_number, discount_redeemed_at=review.discount_redeemed_at, created_at=review.created_at, updated_at=review.updated_at) for review in reviews]
        return PaginatedReviewsResponse(items=items, page=page, page_size=page_size, total=total)


@router.post("/commissions", response_model=CreatedOrderResponse)
def create_commission_request(background_tasks: BackgroundTasks, customer_name: str = Form(...), customer_email: str = Form(...), customer_phone: str = Form(...), category_id: int | None = Form(default=None), custom_category_name: str = Form(default=""), instructions: str = Form(...), medium: str = Form(..., max_length=255), size: str = Form(...), files: list[UploadFile] | None = File(default=None)) -> CreatedOrderResponse:
    with SessionLocal() as session:
        submitted_status = get_status_by_name(session, STATUS_SUBMITTED)
        order_number = generate_order_number(session)
        customer_name_value = customer_name.strip()
        customer_email_value = normalize_customer_email(customer_email)
        customer_phone_value = customer_phone.strip()
        instructions_value = instructions.strip()
        medium_value = medium.strip()
        size_value = size.strip()
        if not customer_name_value or not customer_email_value or not customer_phone_value or not instructions_value or not medium_value or not size_value:
            raise HTTPException(status_code=400, detail="Name, email, phone, instructions, medium, and size are required.")
        selected_category: CommissionCategory | None = None
        custom_category = custom_category_name.strip() or None
        if category_id:
            selected_category = read_one(session, CommissionCategory, "select * from commission_categories where id = :id", {"id": category_id})
            if not selected_category:
                raise HTTPException(status_code=404, detail="Service not found.")
            if selected_category.is_archived:
                raise HTTPException(status_code=400, detail="Archived services cannot be selected.")
        elif not custom_category:
            raise HTTPException(status_code=400, detail="Service selection is required.")
        upload_files = files or []
        if len(upload_files) > 5:
            raise HTTPException(status_code=400, detail="You can upload at most 5 reference images.")
        if upload_files and (not AWS_REGION or not S3_BUCKET):
            raise HTTPException(status_code=400, detail="Commission uploads are not configured.")
        prepared_files = read_commission_uploads(upload_files)
        order = CommissionRequest(order_number=order_number, customer_name=customer_name_value, customer_email=customer_email_value, customer_phone=customer_phone_value, category_id=selected_category.id if selected_category else None, custom_category_name=custom_category, instructions=instructions_value, medium=medium_value, size=size_value, status_id=submitted_status.id)
        with pending_uploads() as put:
            session.add(order)
            if prepared_files:
                session.flush()
            for file, content in prepared_files:
                filename = (file.filename or "reference-image")[:255]
                key = f"commissions/{order_number}/{secrets.token_hex(16)}"
                put(key, content, file.content_type)
                session.add(CommissionFile(commission_request_id=order.id, file_name=filename, s3_key=key, content_type=file.content_type, size_bytes=len(content)))
            session.commit()
        background_tasks.add_task(deliver_order_email, order.customer_email, f"Your commission request {order_number}", order_number, "commission_submission.txt")
        background_tasks.add_task(
            deliver_order_email, ADMIN_EMAIL, f"New commission request {order_number}", order_number, "order_submitted_admin.txt",
            submission_type="commission request", item_name=selected_category.name if selected_category else custom_category or "Custom",
            customer=f"{order.customer_name} ({order.customer_email})", status=STATUS_SUBMITTED,
        )
        return CreatedOrderResponse(order_number=order_number)


def get_order_record(session: Session, order_number: str) -> CommissionRequest | GalleryOrder | GalleryInquiry:
    order_number = normalize_order_number(order_number)
    order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
    if order:
        return order
    gallery_order = read_one(session, GalleryOrder, "select * from gallery_orders where order_number = :order_number", {"order_number": order_number})
    if gallery_order:
        return gallery_order
    gallery_inquiry = read_one(session, GalleryInquiry, "select * from gallery_inquiries where order_number = :order_number", {"order_number": order_number})
    if gallery_inquiry:
        return gallery_inquiry
    raise HTTPException(status_code=404, detail="Order not found.")


@router.get("/orders/{order_number}", response_model=CommissionOrderResponse)
def get_order(order_number: str, authorization: str | None = Header(default=None)) -> CommissionOrderResponse:
    with SessionLocal() as session:
        admin_user = try_get_current_admin_user(session, authorization)
        order = get_order_record(session, order_number)
        if isinstance(order, CommissionRequest):
            return build_order_response_for_request(session, order, viewer_is_admin=bool(admin_user))
        return build_gallery_order_response(session, order, viewer_is_admin=bool(admin_user))


@router.get("/orders/{order_number}/images/{file_id}", response_model=CommissionFileResponse)
def get_order_image(order_number: str, file_id: int) -> CommissionFileResponse:
    with SessionLocal() as session:
        order = get_order_record(session, order_number)
        if file_id < 0:
            file = read_one(session, OrderImage, "select * from order_images where id = :id and order_number = :number", {"id": -file_id, "number": order.order_number})
        elif isinstance(order, CommissionRequest):
            file = read_one(session, CommissionFile, "select * from commission_files where id = :id and commission_request_id = :parent", {"id": file_id, "parent": order.id})
        else:
            if file_id == order.id:
                cover, _ = gallery_order_cover(session, order)
                if cover:
                    return cover
            file = None
        if not file:
            raise HTTPException(status_code=404, detail="Image not found.")
        return build_order_file_response(file)


@router.post("/orders/{order_number}/images", response_model=CommissionFileResponse, status_code=201)
def add_order_image(order_number: str, file: UploadFile = File(...)) -> CommissionFileResponse:
    with SessionLocal() as session:
        order = get_order_record(session, order_number)
        if not AWS_REGION or not S3_BUCKET:
            raise HTTPException(status_code=503, detail="Order image uploads are unavailable.")
        content = file.file.read(ORDER_IMAGE_MAX_BYTES + 1)
        if len(content) > ORDER_IMAGE_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Each order image must be 10 MB or smaller.")
        content_type = detect_order_image_type(content)
        if not content_type:
            raise HTTPException(status_code=400, detail="Choose a valid JPEG, PNG, WebP, GIF, or AVIF image.")
        key = f"commissions/{order.order_number}/attachments/{secrets.token_hex(16)}"
        image = OrderImage(order_number=order.order_number, file_name=(file.filename or "Image")[:255], s3_key=key, content_type=content_type, size_bytes=len(content))
        with pending_uploads() as put:
            put(key, content, content_type)
            session.add(image)
            session.flush()
            response = build_order_file_response(image)
            if not response.file_url:
                raise HTTPException(status_code=503, detail="Unable to open the uploaded image. Please try again.")
            session.commit()
        return response


@router.get("/orders/{order_number}/comments", response_model=list[CommissionCommentResponse])
def list_order_comments(order_number: str, before_id: int | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 30, ids: Annotated[list[int] | None, Query(max_length=100)] = None) -> list[CommissionCommentResponse]:
    with SessionLocal() as session:
        order, model, parent = get_comment_thread(session, order_number)
        # Only server-selected model and column names are interpolated.
        sql = f"select * from {model.__tablename__} where {parent} = :parent_id"
        params = {"parent_id": order.id, "limit": limit}
        if before_id is not None:
            sql += f" and (created_at, id) < (select created_at, id from {model.__tablename__} where {parent} = :parent_id and id = :before_id)"
            params["before_id"] = before_id
        if ids is not None:
            sql += " and id in :ids"
            params["ids"] = ids
        comments = read_all(session, model, sql + " order by created_at desc, id desc limit :limit", params)
        return [build_comment_response_for_order(comment) for comment in reversed(comments)]


@router.post("/orders/{order_number}/comments", response_model=CommissionCommentResponse)
def create_comment(order_number: str, payload: CommissionCommentRequest, background_tasks: BackgroundTasks, authorization: str | None = Header(default=None)) -> CommissionCommentResponse:
    with SessionLocal() as session:
        admin_user = try_get_current_admin_user(session, authorization)
        body = payload.body.strip()
        if not body:
            raise HTTPException(status_code=400, detail="Comment body is required.")
        order, model, parent = get_comment_thread(session, order_number)
        if not order.can_comment:
            raise HTTPException(status_code=400, detail="Gallery payment is still processing.")
        author_role = get_role_by_name(session, ROLE_ADMIN if admin_user else ROLE_CUSTOMER)
        recipient = order.customer_email if admin_user else ADMIN_EMAIL
        comment = model(**{parent: order.id}, author_role=author_role, body=body)
        session.add(comment)
        session.commit()
        background_tasks.add_task(deliver_comment_email, order.kind, comment.id, recipient, order.order_number)
        return build_comment_response_for_order(comment)


def get_comment_and_latest_id_query(session: Session, order_number: str, comment_id: int):
    order, model, parent = get_comment_thread(session, order_number)
    comment = read_one(session, model, f"select * from {model.__tablename__} where id = :id and {parent} = :parent_id", {"id": comment_id, "parent_id": order.id})
    if not comment:
        raise HTTPException(status_code=404, detail="Comment not found.")
    comments = model.__table__
    same_thread = comments.c[parent] == order.id
    latest_comment_id = (
        select(comments.c.id)
        .where(same_thread)
        .order_by(comments.c.created_at.desc(), comments.c.id.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
    )
    return comment, latest_comment_id


@router.patch("/orders/{order_number}/comments/{comment_id}", response_model=CommissionCommentResponse)
def update_comment(order_number: str, comment_id: int, payload: CommissionCommentRequest, authorization: str | None = Header(default=None)) -> CommissionCommentResponse:
    with SessionLocal() as session:
        admin_user = try_get_current_admin_user(session, authorization)
        actor_role = ROLE_ADMIN if admin_user else ROLE_CUSTOMER
        body = payload.body.strip()
        if not body:
            raise HTTPException(status_code=400, detail="Comment body is required.")
        comment, latest_comment_id = get_comment_and_latest_id_query(session, order_number, comment_id)
        if comment_role_name(comment) != actor_role:
            raise HTTPException(status_code=403, detail="You can only edit your own role comments.")

        comments = type(comment).__table__
        result = session.execute(
            update(comments)
            .where(comments.c.id == comment_id, comments.c.id == latest_comment_id)
            .values(body=body)
        )
        if result.rowcount != 1:
            raise HTTPException(status_code=409, detail="Only the last comment can be edited.")
        session.commit()
        refresh(session, comment)
        return build_comment_response_for_order(comment)


@router.delete("/orders/{order_number}/comments/{comment_id}")
def delete_comment(order_number: str, comment_id: int, authorization: str | None = Header(default=None)) -> dict[str, str]:
    with SessionLocal() as session:
        admin_user = try_get_current_admin_user(session, authorization)
        actor_role = ROLE_ADMIN if admin_user else ROLE_CUSTOMER
        comment, latest_comment_id = get_comment_and_latest_id_query(session, order_number, comment_id)
        if comment_role_name(comment) != actor_role:
            raise HTTPException(status_code=403, detail="You can only delete your own role comments.")

        comments = type(comment).__table__
        result = session.execute(
            delete(comments).where(comments.c.id == comment_id, comments.c.id == latest_comment_id)
        )
        if result.rowcount != 1:
            raise HTTPException(status_code=409, detail="Only the last comment can be deleted.")
        session.commit()
        return {"status": "deleted"}


@router.post("/orders/{order_number}/checkout")
def create_order_checkout(order_number: str) -> dict[str, str]:
    with SessionLocal() as session:
        order = get_order_or_404(session, order_number)
        if status_name(order) not in {STATUS_PAYMENT, LEGACY_STATUS_QUOTED} or not order.quote_amount_cents:
            raise HTTPException(status_code=400, detail="This order is not ready for payment.")
        if not STRIPE_SECRET_KEY:
            raise HTTPException(status_code=400, detail="Stripe is not configured.")
        checkout = create_checkout_session(
            success_url=f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order.order_number}?checkout_session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order.order_number}",
            customer_email=order.customer_email,
            amount_cents=order.quote_amount_cents,
            product_name=f"Commission {order.order_number}",
            metadata={"order_number": order.order_number, "order_kind": "commission"},
            promotion_code_id=available_review_promotion_code(session, order.customer_email),
        )
        return {"url": checkout.url}


@router.post("/gallery/{item_id}/inquiries", response_model=CreatedOrderResponse)
def create_gallery_inquiry(item_id: int, payload: GalleryInquiryRequest, background_tasks: BackgroundTasks) -> CreatedOrderResponse:
    with SessionLocal() as session:
        item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id})
        if not item or not item.is_published:
            raise HTTPException(status_code=404, detail="Gallery item not found.")
        customer_email = normalize_customer_email(payload.customer_email)
        body = payload.body.strip()
        if not customer_email or not body:
            raise HTTPException(status_code=400, detail="Email and question message are required.")
        order_number = generate_order_number(session)
        inquiry = GalleryInquiry(order_number=order_number, gallery_item_id=item.id, item_title=item.title, item_image_url=item.image_url, amount_cents=item.price_cents, status_id=get_status_by_name(session, STATUS_INQUIRY).id, customer_name="Customer", customer_email=customer_email)
        session.add(inquiry)
        session.flush()
        author_role = get_role_by_name(session, ROLE_CUSTOMER)
        comment = GalleryInquiryComment(gallery_inquiry_id=inquiry.id, author_role_id=author_role.id, body=body)
        session.add(comment)
        session.commit()
        background_tasks.add_task(
            deliver_order_email, ADMIN_EMAIL, f"New gallery inquiry {order_number}", order_number, "order_submitted_admin.txt",
            submission_type="gallery inquiry", item_name=inquiry.item_title, customer=inquiry.customer_email, status=STATUS_INQUIRY,
        )
        return CreatedOrderResponse(order_number=order_number)


@router.post("/gallery/{item_id}/checkout", response_model=dict[str, str])
def create_gallery_checkout(item_id: int, background_tasks: BackgroundTasks, payload: GalleryCheckoutRequest | None = None) -> dict[str, str] | JSONResponse:
    with SessionLocal() as session:
        if not STRIPE_SECRET_KEY:
            raise HTTPException(status_code=400, detail="Stripe is not configured.")
        resume_key = gallery_checkout_resume_key(payload, f"gallery:{item_id}")
        item = get_gallery_item_for_checkout(session, item_id, resume_key, background_tasks)
        if not isinstance(item, GalleryItem):
            return item
        order_number = generate_order_number(session)
        checkout = begin_gallery_checkout(session, item=item, customer_email="", success_url=f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}?checkout_session_id={{CHECKOUT_SESSION_ID}}", cancel_url=f"{PUBLIC_APP_BASE_URL.rstrip('/')}", metadata={"order_kind": "gallery", "order_number": order_number, "gallery_item_id": str(item.id)}, resume_key=resume_key)
        return {"url": checkout.url}


@router.post("/gallery-inquiries/{order_number}/checkout", response_model=dict[str, str])
def create_gallery_inquiry_checkout(order_number: str, background_tasks: BackgroundTasks, payload: GalleryCheckoutRequest | None = None) -> dict[str, str] | JSONResponse:
    with SessionLocal() as session:
        inquiry = get_gallery_inquiry_or_404(session, order_number)
        if inquiry.is_paid:
            raise HTTPException(status_code=409, detail="This inquiry has already been paid.")
        if not inquiry.gallery_item_id:
            raise HTTPException(status_code=400, detail="This inquiry cannot be purchased.")
        if not STRIPE_SECRET_KEY:
            raise HTTPException(status_code=400, detail="Stripe is not configured.")
        resume_key = gallery_checkout_resume_key(payload, f"inquiry:{inquiry.order_number}")
        item = get_gallery_item_for_checkout(session, inquiry.gallery_item_id, resume_key, background_tasks)
        if not isinstance(item, GalleryItem):
            return item
        refresh(session, inquiry)
        order_url = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{inquiry.order_number}"
        checkout = begin_gallery_checkout(
            session, item=item, customer_email=inquiry.customer_email, amount_cents=inquiry.amount_cents,
            success_url=f"{order_url}?checkout_session_id={{CHECKOUT_SESSION_ID}}", cancel_url=order_url,
            metadata={"order_kind": "gallery_inquiry", "order_number": inquiry.order_number, "gallery_item_id": str(item.id)},
            promotion_code_id=available_review_promotion_code(session, inquiry.customer_email), resume_key=resume_key,
        )
        return {"url": checkout.url}


@router.post("/orders/{order_number}/confirm-payment", response_model=CommissionOrderResponse)
def confirm_checkout(order_number: str, payload: CheckoutConfirmRequest, background_tasks: BackgroundTasks) -> CommissionOrderResponse:
    order_number = normalize_order_number(order_number)
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=400, detail="Stripe is not configured.")
    checkout_session = stripe.checkout.Session.retrieve(payload.checkout_session_id)
    checkout_order_number = checkout_session.metadata.get("order_number")
    if not checkout_order_number or normalize_order_number(checkout_order_number) != order_number:
        raise HTTPException(status_code=400, detail="Checkout session does not match the order.")
    if checkout_session.payment_status != "paid":
        raise HTTPException(status_code=400, detail="Checkout session is not paid.")
    with SessionLocal() as session:
        if checkout_session.metadata.get("order_kind") in {"gallery", "gallery_inquiry"}:
            gallery_order = get_or_create_paid_gallery_order(session, checkout_session)
            if gallery_order.order_number != order_number:
                raise HTTPException(status_code=400, detail="Checkout session does not match the order.")
            complete_gallery_payment(session, gallery_order, checkout_session, background_tasks)
            return build_gallery_order_response(session, gallery_order, viewer_is_admin=False)
        order = get_order_or_404(session, order_number)
        complete_commission_payment(session, order, checkout_session, background_tasks)
        return build_order_response_for_request(session, order, viewer_is_admin=False)


@router.post("/orders/{order_number}/review", response_model=ReviewResponse)
def submit_order_review(order_number: str, payload: ReviewRequest, background_tasks: BackgroundTasks) -> ReviewResponse:
    order_number = normalize_order_number(order_number)
    rating = payload.rating
    body = payload.body.strip()
    if rating < 1 or rating > 5:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5.")
    if not body:
        raise HTTPException(status_code=400, detail="Review text is required.")
    with SessionLocal() as session:
        existing_review = get_review_for_order(session, order_number)
        if existing_review:
            raise HTTPException(status_code=400, detail="A review was already submitted for this order.")
        order, order_kind, customer_email = get_reviewable_order(session, order_number)
        if not customer_email:
            raise HTTPException(status_code=400, detail="This order is missing a customer email.")
        discount_awarded = review_discount_eligible(session, customer_email)
        review = CustomerReview(order_number=order_number, order_kind=order_kind, customer_email=customer_email, rating=rating, body=body, discount_awarded=discount_awarded)
        session.add(review)
        session.flush()
        if discount_awarded:
            if not STRIPE_SECRET_KEY:
                raise HTTPException(status_code=400, detail="Stripe is not configured.")
            create_review_reward(session, review)
        session.commit()
        background_tasks.add_task(deliver_order_email, ADMIN_EMAIL, f"New customer review for order {order_number}", order_number, "order_review_admin.txt", customer=customer_email, rating=str(rating), body=body)
        return build_review_response(review)


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request, background_tasks: BackgroundTasks, stripe_signature: str | None = Header(default=None, alias="Stripe-Signature")) -> dict[str, bool]:
    if not STRIPE_SECRET_KEY or not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=400, detail="Stripe webhook is not configured.")
    if not stripe_signature:
        raise HTTPException(status_code=400, detail="Missing Stripe signature.")
    payload = await request.body()
    try:
        event = stripe.Webhook.construct_event(payload, stripe_signature, STRIPE_WEBHOOK_SECRET)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook payload.") from exc
    except stripe.error.SignatureVerificationError as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook signature.") from exc

    if event["type"] != "checkout.session.completed":
        return {"received": True}

    checkout_session = event["data"]["object"]
    if checkout_session.get("payment_status") != "paid":
        return {"received": True}
    if checkout_session.get("metadata", {}).get("order_kind") in {"gallery", "gallery_inquiry"}:
        checkout_session_id = checkout_session.get("id")
        if not checkout_session_id:
            raise HTTPException(status_code=503, detail="Paid gallery checkout is missing its session ID.")
        with SessionLocal() as session:
            order = get_or_create_paid_gallery_order(session, checkout_session)
            complete_gallery_payment(session, order, checkout_session, background_tasks)
        return {"received": True}
    order_number = checkout_session.get("metadata", {}).get("order_number")
    checkout_session_id = checkout_session.get("id")
    if not order_number or not checkout_session_id:
        return {"received": True}

    order_number = normalize_order_number(order_number)
    with SessionLocal() as session:
        order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
        if order:
            complete_commission_payment(session, order, checkout_session, background_tasks)
    return {"received": True}


@router.post("/admin/orders/{order_number}/quote", response_model=OrderQuoteResponse)
def set_order_quote(order_number: str, payload: QuoteRequest, background_tasks: BackgroundTasks, authorization: str | None = Header(default=None)) -> OrderQuoteResponse:
    order_number = normalize_order_number(order_number)
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        items = parse_quote_items(payload)
        changed_at = datetime.now(timezone.utc)
        order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
        if order:
            if status_name(order) not in {STATUS_SUBMITTED, LEGACY_STATUS_SUBMITTED}:
                raise HTTPException(status_code=400, detail="Only submitted orders can be quoted.")
            status = STATUS_PAYMENT
            amount = sum(cents for _, cents in items)
            result = session.execute(update(CommissionRequest).where(
                CommissionRequest.id == order.id, CommissionRequest.status_id == order.status_id,
            ).values(quote_amount_cents=amount, status_id=get_status_by_name(session, status).id, updated_at=changed_at))
            if result.rowcount != 1:
                raise HTTPException(status_code=409, detail="This order has already been quoted. Refresh the order.")
            save_quote_items(session, order_number, items)
        else:
            order = get_gallery_inquiry_or_404(session, order_number)
            if order.gallery_item_id is not None:
                lock_gallery_item(session, order.gallery_item_id)
                refresh(session, order)
            status = order.status.name if order.status else STATUS_INQUIRY
            if status != STATUS_INQUIRY:
                raise HTTPException(status_code=400, detail="Only open inquiries can be quoted.")
            if load_quote_items(session, order_number):
                raise HTTPException(status_code=400, detail="This quote has already been finalized.")
            amount = order.amount_cents = save_quote_items(session, order_number, items)
            order.updated_at = changed_at
        session.commit()
        if isinstance(order, CommissionRequest):
            background_tasks.add_task(send_order_status_email, order.customer_email, order_number, status)
        return OrderQuoteResponse(status=status, quote_amount_cents=amount, payable_amount_cents=amount, quote_items=load_quote_items(session, order_number), updated_at=changed_at)


@router.post("/admin/orders/{order_number}/status", response_model=OrderStatusResponse)
def update_order_status(order_number: str, payload: StatusUpdateRequest, background_tasks: BackgroundTasks, authorization: str | None = Header(default=None)) -> OrderStatusResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        order = get_order_record(session, order_number)
        gallery = not isinstance(order, CommissionRequest)
        if gallery and not order.is_paid:
            raise HTTPException(status_code=400, detail="Gallery payment is still processing.")
        current = order.status.name if order.status else None
        if current in (STATUS_SHIPPED, LEGACY_STATUS_SHIPPED):
            expected = STATUS_DELIVERED
        elif current in (STATUS_IN_PROGRESS, LEGACY_STATUS_IN_PROGRESS) or (gallery and current == STATUS_ORDERED):
            expected = STATUS_SHIPPED
        else:
            expected = None
        if payload.status != expected:
            raise HTTPException(status_code=400, detail="Order status can only advance after payment and in sequence.")
        tracking_link = order.tracking_link
        if payload.status == STATUS_SHIPPED:
            tracking_link = (payload.tracking_link or "").strip()
            if not tracking_link:
                raise HTTPException(status_code=400, detail="A tracking link is required before shipping.")
        model = type(order)
        changed_at = datetime.now(timezone.utc)
        result = session.execute(update(model).where(model.id == order.id, model.status_id == order.status_id).values(
            status_id=get_status_by_name(session, payload.status).id, tracking_link=tracking_link, updated_at=changed_at,
        ))
        if result.rowcount != 1:
            raise HTTPException(status_code=409, detail="The status already changed. Refresh the order.")
        offer = payload.status == STATUS_DELIVERED and review_discount_eligible(session, order.customer_email)
        session.commit()
        background_tasks.add_task(send_order_status_email, order.customer_email, order.order_number, payload.status, offer)
        return OrderStatusResponse(status=payload.status, tracking_link=tracking_link, updated_at=changed_at)


@router.get("/admin/gallery", response_model=list[GallerySummary])
def list_admin_gallery_items(authorization: str | None = Header(default=None)) -> list[GallerySummary]:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        items = read_all(session, GalleryItem, "select * from gallery_items order by is_published desc, display_order asc, id asc", with_images=True)
        return [build_gallery_summary(item) for item in items]


@router.get("/admin/gallery/{item_id}", response_model=GalleryItemResponse)
def get_admin_gallery_item(item_id: int, authorization: str | None = Header(default=None)) -> GalleryItemResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id}, with_images=True)
        if not item:
            raise HTTPException(status_code=404, detail="Gallery item not found.")
        return build_gallery_item_response(item)


@router.patch("/admin/gallery/{item_id}/publication")
def set_gallery_publication(item_id: int, is_published: bool, authorization: str | None = Header(default=None)) -> dict[str, bool]:
    with SessionLocal.begin() as session:
        get_current_admin_user(session, authorization)
        result = session.execute(update(GalleryItem).where(GalleryItem.id == item_id).values(is_published=is_published))
        if not result.rowcount:
            raise HTTPException(status_code=404, detail="Gallery item not found.")
        return {"isPublished": is_published}


@router.post("/admin/gallery", response_model=GalleryItemResponse)
def create_gallery_item(
    title: str = Form(...),
    description: str = Form(...),
    price_amount: str = Form(default=""),
    files: list[UploadFile] | None = File(default=None),
    authorization: str | None = Header(default=None),
) -> GalleryItemResponse:
    with SessionLocal() as session, pending_uploads() as put:
        get_current_admin_user(session, authorization)
        uploaded_files = files or []
        if not uploaded_files:
            raise HTTPException(status_code=400, detail="Choose at least one image before saving this gallery item.")
        if len(uploaded_files) > 5:
            raise HTTPException(status_code=400, detail="You can upload at most 5 gallery images.")
        max_order = session.scalar(text("select max(display_order) from gallery_items"))
        item = GalleryItem(display_order=(max_order or 0) + 10, is_published=True)
        item.title = title.strip()
        item.description = description.strip()
        if price_amount.strip():
            try:
                amount = Decimal(price_amount).quantize(Decimal("0.01"))
            except InvalidOperation as exc:
                raise HTTPException(status_code=400, detail="Price must be a valid dollar amount.") from exc
            if amount <= 0:
                raise HTTPException(status_code=400, detail="Price must be greater than zero.")
            item.price_cents = int(amount * 100)
            item.is_sold = False
        else:
            item.price_cents = None
        item.images = upload_gallery_images(uploaded_files, put)
        sync_gallery_cover_image(item)
        session.add(item)
        session.flush()
        response = build_gallery_item_response(item)
        session.commit()
        return response


@router.patch("/admin/gallery/{item_id}", response_model=GalleryItemResponse)
def update_gallery_item(
    item_id: int,
    title: str = Form(...),
    description: str = Form(...),
    price_amount: str = Form(default=""),
    is_published: bool | None = Form(default=None),
    existing_image_ids: list[int] | None = Form(default=None),
    files: list[UploadFile] | None = File(default=None),
    authorization: str | None = Header(default=None),
) -> GalleryItemResponse:
    with SessionLocal() as session, pending_uploads() as put:
        get_current_admin_user(session, authorization)
        item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id}, with_images=True)
        if not item:
            raise HTTPException(status_code=404, detail="Gallery item not found.")
        uploaded_files = files or []
        if len(uploaded_files) > 5:
            raise HTTPException(status_code=400, detail="You can upload at most 5 gallery images.")
        item.title = title.strip()
        item.description = description.strip()
        if is_published is not None:
            item.is_published = is_published
        if price_amount.strip():
            try:
                amount = Decimal(price_amount).quantize(Decimal("0.01"))
            except InvalidOperation as exc:
                raise HTTPException(status_code=400, detail="Price must be a valid dollar amount.") from exc
            if amount <= 0:
                raise HTTPException(status_code=400, detail="Price must be greater than zero.")
            item.price_cents = int(amount * 100)
            item.is_sold = False
        else:
            item.price_cents = None
        if uploaded_files:
            item.images[:] = upload_gallery_images(uploaded_files, put)
        elif not item.images and (item.s3_key or item.image_url) and existing_image_ids in (None, [0]):
            # Older items have only a parent cover with a synthetic display ID of 0.
            item.images.append(GalleryItemImage(image_url=item.image_url, s3_key=item.s3_key, display_order=10))
        elif existing_image_ids is not None:
            image_by_id = {image.id: image for image in item.images}
            if len(image_by_id) != len(existing_image_ids) or set(image_by_id) != set(existing_image_ids):
                raise HTTPException(status_code=400, detail="Image order does not match this gallery item.")
            item.images[:] = [image_by_id[image_id] for image_id in existing_image_ids]
            for index, image in enumerate(item.images, start=1):
                image.display_order = index * 10
        if not item.images:
            raise HTTPException(status_code=400, detail="Choose at least one image before saving this gallery item.")
        sync_gallery_cover_image(item)
        session.flush()
        response = build_gallery_item_response(item)
        session.commit()
        return response


@router.post("/admin/gallery/reorder")
def reorder_gallery_items(payload: GalleryReorderRequest, authorization: str | None = Header(default=None)) -> dict[str, str]:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        items = read_all(session, GalleryItem, "select * from gallery_items where id in :ids", {"ids": payload.ordered_ids})
        item_by_id = {item.id: item for item in items}
        if len(item_by_id) != len(payload.ordered_ids):
            raise HTTPException(status_code=400, detail="Reorder payload does not match gallery items.")
        for index, item_id in enumerate(payload.ordered_ids, start=1):
            item_by_id[item_id].display_order = index * 10
        session.commit()
        return {"status": "ok"}
