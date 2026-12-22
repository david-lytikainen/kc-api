from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from hashlib import sha256
import hmac
from pathlib import Path
import secrets
import smtplib
from string import ascii_uppercase

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, BackgroundTasks, File, Form, Header, HTTPException, Query, Request, UploadFile
import jwt
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
import stripe

from app.config import ADMIN_EMAIL, ADMIN_NAME, ADMIN_PASSWORD, AWS_REGION, JWT_SECRET, MAIL_PASSWORD, MAIL_PORT, MAIL_SERVER, MAIL_USERNAME, PUBLIC_APP_BASE_URL, S3_BUCKET, STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET, SessionLocal
from app.image_uploads import detect_order_image_type, prepare_image_upload
from app.reads import read_all, read_one, refresh
from app.dto import AdminReviewResponse, AuthResponse, CategoryCreateRequest, CategoryResponse, CategoryUpdateRequest, CheckoutConfirmRequest, CommissionCommentRequest, CommissionCommentResponse, CommissionFileResponse, CommissionOrderResponse, CommissionOrderSummaryResponse, GalleryCheckoutRequest, GalleryInquiryRequest, GalleryItemImageResponse, GalleryItemResponse, GalleryReorderRequest, LoginRequest, PaginatedOrdersResponse, PaginatedReviewsResponse, QuoteRequest, QuoteItemResponse, ReviewRequest, ReviewResponse, StatusUpdateRequest, UserResponse
from app.models import ROLE_ADMIN, ROLE_CUSTOMER, STATUS_DELIVERED, STATUS_IN_PROGRESS, STATUS_INQUIRY, STATUS_ORDERED, STATUS_PAYMENT, STATUS_SHIPPED, STATUS_SUBMITTED, CommissionCategory, CommissionComment, CommissionFile, CommissionRequest, CommissionStatusType, CustomerReview, GalleryInquiry, GalleryInquiryComment, GalleryItem, GalleryItemImage, GalleryOrder, GalleryOrderComment, OrderImage, OrderQuoteItem, Role, ShippingAddressFields


router = APIRouter()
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


def get_s3_client():
    return boto3.client("s3", region_name=AWS_REGION)


def build_presigned_s3_url(s3_key: str | None, fallback_url: str = "") -> str:
    if not s3_key or not AWS_REGION or not S3_BUCKET:
        return fallback_url
    try:
        return get_s3_client().generate_presigned_url("get_object", Params={"Bucket": S3_BUCKET, "Key": s3_key}, ExpiresIn=3600)
    except Exception:
        return fallback_url


def send_plain_email(recipient: str, subject: str, body: str) -> bool:
    if not recipient or not MAIL_SERVER or not MAIL_USERNAME:
        return False
    message = EmailMessage()
    message["From"] = MAIL_USERNAME
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    try:
        with smtplib.SMTP(MAIL_SERVER, MAIL_PORT) as server:
            server.starttls()
            if MAIL_USERNAME and MAIL_PASSWORD:
                server.login(MAIL_USERNAME, MAIL_PASSWORD)
            server.send_message(message)
    except Exception:
        return False
    return True


def render_email_template(template_name: str, **context: str) -> str:
    template_path = EMAILS_DIR / template_name
    return template_path.read_text(encoding="utf-8").format(**context)


def build_gallery_item_response(item: GalleryItem) -> GalleryItemResponse:
    images = [
        GalleryItemImageResponse(
            id=image.id,
            image_url=build_presigned_s3_url(image.s3_key, image.image_url),
            source_image_url=image.image_url,
            s3_key=image.s3_key,
            display_order=image.display_order,
        )
        for image in item.images
    ]
    image_url = build_presigned_s3_url(item.s3_key, item.image_url)
    if images:
        image_url = images[0].image_url
    if not images and (item.image_url or item.s3_key):
        images = [GalleryItemImageResponse(id=0, image_url=image_url, source_image_url=item.image_url, s3_key=item.s3_key, display_order=10)]
    return GalleryItemResponse(id=item.id, title=item.title, description=item.description, image_url=image_url, source_image_url=item.image_url, s3_key=item.s3_key, price_cents=item.price_cents, is_sold=item.is_sold, is_published=item.is_published, display_order=item.display_order, created_at=item.created_at, updated_at=item.updated_at, images=images)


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
    if item and item.price_cents is not None:
        item.price_cents = None
        item.is_sold = True
    if item and item.reserved_checkout_session_id == order.stripe_checkout_session_id:
        item.reservation_expires_at = None
        item.reserved_checkout_session_id = None
    if mark_review_discount_redeemed(session, checkout_promotion_code_id(checkout_session), order.order_number):
        order.applied_review_discount_cents = checkout_discount_cents(checkout_session)


def complete_gallery_payment(session: Session, order: GalleryOrder | GalleryInquiry, checkout_session: dict) -> None:
    checkout_id = checkout_session["id"]
    if order.stripe_checkout_session_id not in (None, checkout_id):
        raise HTTPException(status_code=409, detail="Another checkout already belongs to this order.")
    if order.is_paid:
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
        return

    order.stripe_checkout_session_id = checkout_id
    if isinstance(order, GalleryInquiry):
        order.amount_cents = gallery_checkout_amount(checkout_session)
    mark_gallery_order_paid(session, order, checkout_session)
    session.commit()
    send_admin_payment_email(order.customer_name, "gallery", order.order_number)
    if order.customer_email:
        link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order.order_number}"
        send_plain_email(order.customer_email, f"Your gallery order {order.order_number}", render_email_template("gallery_order.txt", order_number=order.order_number, link=link))
    refresh(session, order)


def build_category_response(category: CommissionCategory) -> CategoryResponse:
    return CategoryResponse(id=category.id, name=category.name, is_archived=category.is_archived, created_at=category.created_at, updated_at=category.updated_at)


def build_review_response(review: CustomerReview) -> ReviewResponse:
    return ReviewResponse(id=review.id, rating=review.rating, body=review.body, discount_awarded=review.discount_awarded, discount_code=review.discount_code, created_at=review.created_at, updated_at=review.updated_at)


def get_review_for_order(session: Session, order_number: str) -> CustomerReview | None:
    return read_one(session, CustomerReview, "select * from customer_reviews where order_number = :order_number", {"order_number": order_number})


def normalize_customer_email(value: str) -> str:
    return value.strip().lower()


def review_discount_eligible(session: Session, customer_email: str, existing_review_id: int | None = None) -> bool:
    if not customer_email:
        return False
    prior_reviews = read_all(session, CustomerReview, "select * from customer_reviews where customer_email = :customer_email", {"customer_email": customer_email})
    if existing_review_id is not None:
        prior_reviews = [review for review in prior_reviews if review.id != existing_review_id]
    return not prior_reviews


def available_review_promotion_code(session: Session, customer_email: str) -> str | None:
    if not customer_email:
        return None
    review = read_one(session, CustomerReview, "select * from customer_reviews where customer_email = :customer_email and discount_awarded = true and discount_redeemed_at is null and stripe_promotion_code_id is not null order by created_at asc limit 1", {"customer_email": normalize_customer_email(customer_email)})
    return review.stripe_promotion_code_id if review else None


def checkout_promotion_code_id(checkout_session: dict) -> str | None:
    discounts = checkout_session.get("total_details", {}).get("breakdown", {}).get("discounts", [])
    for entry in discounts:
        promotion_code = (entry.get("discount") or {}).get("promotion_code")
        if isinstance(promotion_code, dict):
            return promotion_code.get("id")
        if promotion_code:
            return promotion_code
    return None


def checkout_discount_cents(checkout_session: dict) -> int:
    return int(checkout_session.get("total_details", {}).get("amount_discount") or 0)


def mark_review_discount_redeemed(session: Session, promotion_code_id: str | None, order_number: str) -> bool:
    if not promotion_code_id:
        return False
    review = read_one(session, CustomerReview, "select * from customer_reviews where stripe_promotion_code_id = :stripe_promotion_code_id", {"stripe_promotion_code_id": promotion_code_id})
    if not review or review.discount_redeemed_at:
        return False
    review.discount_redeemed_order_number = order_number
    review.discount_redeemed_at = datetime.now(timezone.utc)
    return True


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


def settle_previous_gallery_checkout(session: Session, checkout_session_id: str, checkout_session: dict) -> None:
    order = get_or_create_paid_gallery_order(session, checkout_session)
    complete_gallery_payment(session, order, checkout_session)
    raise HTTPException(status_code=409, detail="This artwork has just been sold. Please refresh the gallery.")


def gallery_checkout_resume_key(payload: GalleryCheckoutRequest | None, scope: str) -> str | None:
    if payload and payload.resume_token:
        return sha256(f"{scope}:{payload.resume_token}".encode()).hexdigest()
    return None


def get_gallery_item_for_checkout(session: Session, item_id: int, resume_key: str | None) -> tuple[GalleryItem, str | None]:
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
                    return item, previous_checkout["url"]
                raise reserved_error
            try:
                previous_checkout = stripe.checkout.Session.expire(previous_id)
            except stripe.StripeError as exc:
                try:
                    previous_checkout = stripe.checkout.Session.retrieve(previous_id)
                except stripe.StripeError:
                    raise HTTPException(status_code=503, detail="Unable to confirm the previous checkout. Please try again shortly.") from exc
        if previous_checkout.get("payment_status") == "paid":
            settle_previous_gallery_checkout(session, previous_id, previous_checkout)
        if previous_checkout.get("status") == "complete":
            raise HTTPException(status_code=409, detail="Payment for this artwork is still processing. Please check back shortly.")
        if previous_checkout.get("status") != "expired":
            raise HTTPException(status_code=503, detail="Unable to close the previous checkout. Please try again shortly.")
        item.reservation_expires_at = None
        item.reserved_checkout_session_id = None
    return item, None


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


def load_order_comments(session: Session, order_id: int) -> list[CommissionComment]:
    return read_all(session, CommissionComment, "select * from commission_comments where commission_request_id = :commission_request_id order by created_at asc, id asc", {"commission_request_id": order_id})


def load_gallery_inquiry_comments(session: Session, inquiry_id: int) -> list[GalleryInquiryComment]:
    return read_all(session, GalleryInquiryComment, "select * from gallery_inquiry_comments where gallery_inquiry_id = :gallery_inquiry_id order by created_at asc, id asc", {"gallery_inquiry_id": inquiry_id})


def load_gallery_order_comments(session: Session, order_id: int) -> list[GalleryOrderComment]:
    return read_all(session, GalleryOrderComment, "select * from gallery_order_comments where gallery_order_id = :gallery_order_id order by created_at asc, id asc", {"gallery_order_id": order_id})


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
    comments = load_order_comments(session, order.id)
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
    return CommissionOrderResponse(order_kind="commission", order_number=order.order_number, customer_name=order.customer_name, customer_email=order.customer_email, customer_phone=order.customer_phone, gallery_item_id=None, category_name=category_name, category_id=order.category_id, custom_category_name=order.custom_category_name, instructions=order.instructions, medium=order.medium, size=order.size, status=status_name(order), quote_amount_cents=order.quote_amount_cents, payable_amount_cents=payable_amount_cents, applied_review_discount_cents=order.applied_review_discount_cents, gallery_image_url=None, payment_pending=False, tracking_link=order.tracking_link, quote_items=load_quote_items(session, order.order_number), created_at=order.created_at, updated_at=order.updated_at, viewer_is_admin=viewer_is_admin, files=response_files, comments=[build_comment_response_for_order(comment) for comment in comments], review=build_review_response(review) if review else None, can_leave_review=can_leave_review, review_discount_eligible=discount_eligible, review_discount_available=review_discount_available, **admin_shipping_fields(order, viewer_is_admin))


def build_gallery_order_response(session: Session, order: GalleryOrder | GalleryInquiry, viewer_is_admin: bool) -> CommissionOrderResponse:
    from_inquiry = isinstance(order, GalleryInquiry)
    open_inquiry = from_inquiry and not order.is_paid
    item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": order.gallery_item_id}) if order.gallery_item_id else None
    image_url = build_presigned_s3_url(item.s3_key if item else None, order.item_image_url)
    status = order.status.name if order.status else (STATUS_INQUIRY if open_inquiry else STATUS_ORDERED if order.is_paid else STATUS_PAYMENT)
    response_files = [CommissionFileResponse(id=order.id, file_name=order.item_title, file_url=image_url, content_type="image/*", size_bytes=0, created_at=order.created_at)] if image_url else []
    response_files.extend(load_added_order_images(session, order.order_number))
    comments = load_gallery_inquiry_comments(session, order.id) if from_inquiry else load_gallery_order_comments(session, order.id)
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
        gallery_image_url=image_url,
        payment_pending=not order.is_paid and not open_inquiry, tracking_link=order.tracking_link,
        quote_items=load_quote_items(session, order.order_number), created_at=order.created_at, updated_at=order.updated_at,
        viewer_is_admin=viewer_is_admin, files=response_files, comments=[build_comment_response_for_order(comment) for comment in comments],
        review=build_review_response(review) if review else None, can_leave_review=can_leave_review,
        review_discount_eligible=discount_eligible, review_discount_available=False,
        **admin_shipping_fields(order, viewer_is_admin),
    )


def send_admin_submission_email(order_number: str, *, submission_type: str, item_name: str, customer: str, status: str) -> None:
    if not ADMIN_EMAIL:
        return

    link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}"
    send_plain_email(
        ADMIN_EMAIL,
        f"New {submission_type} {order_number}",
        render_email_template(
            "order_submitted_admin.txt",
            submission_type=submission_type,
            item_name=item_name,
            customer=customer or "Contact details pending",
            status=status,
            order_number=order_number,
            link=link,
        ),
    )


def send_admin_payment_email(customer_name: str, order_kind: str, order_number: str) -> None:
    if not ADMIN_EMAIL:
        return

    link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}"
    send_plain_email(
        ADMIN_EMAIL,
        f"Payment received for {order_kind} order {order_number}",
        render_email_template(
            "order_paid_admin.txt",
            customer_name=customer_name,
            order_kind=order_kind,
            order_number=order_number,
            link=link,
        ),
    )


def send_admin_review_email(customer_email: str, order_number: str, rating: int, body: str) -> None:
    if not ADMIN_EMAIL:
        return
    link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}"
    send_plain_email(
        ADMIN_EMAIL,
        f"New customer review for order {order_number}",
        f"A customer left a {rating}-star review for order {order_number}.\n\nCustomer: {customer_email}\nReview: {body}\n\nView the order: {link}",
    )


def send_order_status_email(recipient: str, order_number: str, status: str, review_discount_offer: bool = False) -> None:
    link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}"
    if status == STATUS_DELIVERED:
        template_name = "order_delivered_review_discount.txt" if review_discount_offer else "order_delivered_review.txt"
        send_plain_email(
            recipient,
            f"Order {order_number} delivered",
            render_email_template(template_name, order_number=order_number, link=link),
        )
        return
    send_plain_email(
        recipient,
        f"Order {order_number} status update",
        render_email_template("order_status_update.txt", status=status, link=link)
    )


def update_comment_email_status(comment_kind: str, comment_id: int, email_sent_at: datetime | None, email_error: str | None) -> None:
    with SessionLocal() as session:
        if comment_kind == "commission":
            comment = read_one(session, CommissionComment, "select * from commission_comments where id = :id", {"id": comment_id})
        elif comment_kind == "gallery_inquiry":
            comment = read_one(session, GalleryInquiryComment, "select * from gallery_inquiry_comments where id = :id", {"id": comment_id})
        else:
            comment = read_one(session, GalleryOrderComment, "select * from gallery_order_comments where id = :id", {"id": comment_id})
        if not comment:
            return
        comment.email_sent_at = email_sent_at
        comment.email_error = email_error
        session.commit()


def deliver_comment_email(comment_kind: str, comment_id: int, recipient: str, order_number: str) -> None:
    link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}#comment-{comment_id}"
    sent = send_plain_email(
        recipient,
        f"Comment update for order {order_number}",
        render_email_template("comment_update.txt", order_number=order_number, link=link),
    )
    update_comment_email_status(
        comment_kind,
        comment_id,
        datetime.now(timezone.utc) if sent else None,
        None if sent else "Email failed to send.",
    )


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


def get_order_comment_or_404(session: Session, order: CommissionRequest, comment_id: int) -> CommissionComment:
    comment = read_one(session, CommissionComment, "select * from commission_comments where id = :id", {"id": comment_id})
    if not comment or comment.commission_request_id != order.id:
        raise HTTPException(status_code=404, detail="Comment not found.")
    return comment


def get_gallery_inquiry_comment_or_404(session: Session, inquiry: GalleryInquiry, comment_id: int) -> GalleryInquiryComment:
    comment = read_one(session, GalleryInquiryComment, "select * from gallery_inquiry_comments where id = :id", {"id": comment_id})
    if not comment or comment.gallery_inquiry_id != inquiry.id:
        raise HTTPException(status_code=404, detail="Comment not found.")
    return comment


def get_gallery_order_comment_or_404(session: Session, order: GalleryOrder, comment_id: int) -> GalleryOrderComment:
    comment = read_one(session, GalleryOrderComment, "select * from gallery_order_comments where id = :id", {"id": comment_id})
    if not comment or comment.gallery_order_id != order.id:
        raise HTTPException(status_code=404, detail="Comment not found.")
    return comment


def complete_commission_payment(session: Session, order: CommissionRequest, checkout_session: dict) -> None:
    checkout_session_id = checkout_session["id"]
    if order.stripe_checkout_session_id:
        if order.stripe_checkout_session_id == checkout_session_id and mark_review_discount_redeemed(
            session, checkout_promotion_code_id(checkout_session), order.order_number
        ):
            session.commit()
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
        return

    mark_review_discount_redeemed(session, checkout_promotion_code_id(checkout_session), order.order_number)
    session.commit()
    send_admin_payment_email(order.customer_name, "commission", order.order_number)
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


async def read_commission_uploads(files: list[UploadFile]) -> list[tuple[UploadFile, bytes]]:
    prepared_files: list[tuple[UploadFile, bytes]] = []
    for file in files:
        content = await file.read()
        if not file.content_type or not file.content_type.startswith("image/"):
            raise HTTPException(status_code=400, detail="Reference uploads must be image files.")
        if len(content) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Each reference image must be 10MB or smaller.")
        prepared_files.append((file, content))
    return prepared_files


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/gallery", response_model=list[GalleryItemResponse])
def list_gallery_items() -> list[GalleryItemResponse]:
    with SessionLocal() as session:
        items = read_all(session, GalleryItem, "select * from gallery_items where is_published is true order by display_order asc, id asc")
        return [build_gallery_item_response(item) for item in items]


@router.get("/gallery/{item_id}", response_model=GalleryItemResponse)
def get_gallery_item(item_id: int) -> GalleryItemResponse:
    with SessionLocal() as session:
        item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id})
        if not item or not item.is_published:
            raise HTTPException(status_code=404, detail="Gallery item not found.")
        return build_gallery_item_response(item)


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
def list_admin_orders(page: int = Query(default=1, ge=1), page_size: int = Query(default=10, ge=1, le=50), authorization: str | None = Header(default=None)) -> PaginatedOrdersResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        commission_orders = read_all(session, CommissionRequest, "select * from commission_requests order by created_at desc, id desc")
        gallery_orders = read_all(session, GalleryOrder, "select * from gallery_orders where is_paid is true order by created_at desc, id desc")
        gallery_inquiries = read_all(session, GalleryInquiry, "select * from gallery_inquiries order by created_at desc, id desc")
        total = len(commission_orders) + len(gallery_orders) + len(gallery_inquiries)
        category_ids = [order.category_id for order in commission_orders if order.category_id]
        categories = read_all(session, CommissionCategory, "select * from commission_categories where id in :ids", {"ids": category_ids}) if category_ids else []
        category_by_id = {category.id: category for category in categories}
        summaries = [
            CommissionOrderSummaryResponse(order_number=order.order_number, order_kind="commission", customer_name=order.customer_name, customer_email=order.customer_email, category_name=category_by_id[order.category_id].name if order.category_id and order.category_id in category_by_id else order.custom_category_name or "Custom", status=status_name(order), amount_cents=order.quote_amount_cents, can_open=True, created_at=order.created_at, updated_at=order.updated_at)
            for order in commission_orders
        ] + [
            CommissionOrderSummaryResponse(order_number=order.order_number, order_kind="gallery", customer_name=order.customer_name, customer_email=order.customer_email, category_name=order.item_title, status=order.status.name if order.status else (STATUS_ORDERED if order.is_paid else STATUS_PAYMENT), amount_cents=order.amount_cents, can_open=True, created_at=order.created_at, updated_at=order.updated_at)
            for order in gallery_orders
        ] + [
            CommissionOrderSummaryResponse(order_number=order.order_number, order_kind="gallery" if order.is_paid else "gallery_inquiry", customer_name=order.customer_name, customer_email=order.customer_email, category_name=order.item_title, status=order.status.name if order.status else STATUS_INQUIRY, amount_cents=order.amount_cents, can_open=True, created_at=order.created_at, updated_at=order.updated_at)
            for order in gallery_inquiries
        ]
        summaries.sort(key=lambda order: (order.created_at, order.order_number), reverse=True)
        start = (page - 1) * page_size
        end = start + page_size
        return PaginatedOrdersResponse(items=summaries[start:end], page=page, page_size=page_size, total=total)


@router.get("/admin/reviews", response_model=PaginatedReviewsResponse)
def list_admin_reviews(page: int = Query(default=1, ge=1), page_size: int = Query(default=10, ge=1, le=50), authorization: str | None = Header(default=None)) -> PaginatedReviewsResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        total = session.execute(text("select count(*) from customer_reviews")).scalar_one()
        reviews = read_all(session, CustomerReview, "select * from customer_reviews order by created_at desc, id desc limit :limit offset :offset", {"limit": page_size, "offset": (page - 1) * page_size})
        items = [AdminReviewResponse(id=review.id, order_number=review.order_number, order_kind=review.order_kind, customer_email=review.customer_email, rating=review.rating, body=review.body, discount_awarded=review.discount_awarded, discount_code=review.discount_code, stripe_promotion_code_id=review.stripe_promotion_code_id, discount_redeemed_order_number=review.discount_redeemed_order_number, discount_redeemed_at=review.discount_redeemed_at, created_at=review.created_at, updated_at=review.updated_at) for review in reviews]
        return PaginatedReviewsResponse(items=items, page=page, page_size=page_size, total=total)


@router.post("/commissions", response_model=CommissionOrderResponse)
async def create_commission_request(customer_name: str = Form(...), customer_email: str = Form(...), customer_phone: str = Form(...), category_id: int | None = Form(default=None), custom_category_name: str = Form(default=""), instructions: str = Form(...), medium: str = Form(..., max_length=255), size: str = Form(...), files: list[UploadFile] | None = File(default=None)) -> CommissionOrderResponse:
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
        prepared_files = await read_commission_uploads(upload_files)
        order = CommissionRequest(order_number=order_number, customer_name=customer_name_value, customer_email=customer_email_value, customer_phone=customer_phone_value, category_id=selected_category.id if selected_category else None, custom_category_name=custom_category, instructions=instructions_value, medium=medium_value, size=size_value, status_id=submitted_status.id)
        session.add(order)
        session.commit()
        refresh(session, order)
        if prepared_files:
            client = get_s3_client()
            for file, content in prepared_files:
                filename = file.filename or "reference-image"
                content_type = file.content_type
                key = f"commissions/{order.order_number}/{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{filename}"
                client.put_object(Bucket=S3_BUCKET, Key=key, Body=content, ContentType=content_type)
                session.add(CommissionFile(commission_request_id=order.id, file_name=filename, s3_key=key, content_type=content_type or "application/octet-stream", size_bytes=len(content)))
            session.commit()
        link = f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order.order_number}"
        send_plain_email(order.customer_email, f"Your commission request {order.order_number}", render_email_template("commission_submission.txt", order_number=order.order_number, link=link))
        send_admin_submission_email(
            order.order_number,
            submission_type="commission request",
            item_name=selected_category.name if selected_category else custom_category or "Custom",
            customer=f"{order.customer_name} ({order.customer_email})",
            status=STATUS_SUBMITTED,
        )
        return build_order_response_for_request(session, order, viewer_is_admin=False)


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
        try:
            client = get_s3_client()
            client.put_object(Bucket=S3_BUCKET, Key=key, Body=content, ContentType=content_type)
        except (BotoCoreError, ClientError) as exc:
            raise HTTPException(status_code=503, detail="Unable to upload the image. Please try again.") from exc
        try:
            session.add(image)
            session.flush()
            response = build_order_file_response(image)
            if not response.file_url:
                raise HTTPException(status_code=503, detail="Unable to open the uploaded image. Please try again.")
            session.commit()
        except (SQLAlchemyError, HTTPException):
            try:
                client.delete_object(Bucket=S3_BUCKET, Key=key)
            except (BotoCoreError, ClientError):
                pass
            raise
        return response


@router.get("/orders/{order_number}/comments", response_model=list[CommissionCommentResponse])
def list_order_comments(order_number: str) -> list[CommissionCommentResponse]:
    with SessionLocal() as session:
        order = get_order_record(session, order_number)
        if isinstance(order, CommissionRequest):
            comments = load_order_comments(session, order.id)
        elif isinstance(order, GalleryOrder):
            comments = load_gallery_order_comments(session, order.id)
        else:
            comments = load_gallery_inquiry_comments(session, order.id)
        return [build_comment_response_for_order(comment) for comment in comments]


@router.post("/orders/{order_number}/comments", response_model=CommissionCommentResponse)
def create_comment(order_number: str, payload: CommissionCommentRequest, background_tasks: BackgroundTasks, authorization: str | None = Header(default=None)) -> CommissionCommentResponse:
    order_number = normalize_order_number(order_number)
    with SessionLocal() as session:
        admin_user = try_get_current_admin_user(session, authorization)
        author_role = get_role_by_name(session, ROLE_ADMIN if admin_user else ROLE_CUSTOMER)
        body = payload.body.strip()
        if not body:
            raise HTTPException(status_code=400, detail="Comment body is required.")
        order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
        if not order:
            gallery_order = read_one(session, GalleryOrder, "select * from gallery_orders where order_number = :order_number", {"order_number": order_number})
            if gallery_order:
                if not gallery_order.is_paid:
                    raise HTTPException(status_code=400, detail="Gallery payment is still processing.")
                comment = GalleryOrderComment(gallery_order_id=gallery_order.id, author_role_id=author_role.id, body=body)
                session.add(comment)
                session.commit()
                refresh(session, comment)
                recipient = gallery_order.customer_email if author_role.name == ROLE_ADMIN else ADMIN_EMAIL
                if recipient:
                    background_tasks.add_task(deliver_comment_email, "gallery", comment.id, recipient, gallery_order.order_number)
                return build_comment_response_for_order(comment)
            inquiry = read_one(session, GalleryInquiry, "select * from gallery_inquiries where order_number = :order_number", {"order_number": order_number})
            if not inquiry:
                raise HTTPException(status_code=404, detail="Order not found.")
            comment = GalleryInquiryComment(gallery_inquiry_id=inquiry.id, author_role_id=author_role.id, body=body)
            session.add(comment)
            session.commit()
            refresh(session, comment)
            recipient = inquiry.customer_email if author_role.name == ROLE_ADMIN else ADMIN_EMAIL
            if recipient:
                background_tasks.add_task(deliver_comment_email, "gallery_inquiry", comment.id, recipient, inquiry.order_number)
            return build_comment_response_for_order(comment)
        comment = CommissionComment(commission_request_id=order.id, author_role_id=author_role.id, body=body)
        session.add(comment)
        session.commit()
        refresh(session, comment)
        recipient = order.customer_email if author_role.name == ROLE_ADMIN else ADMIN_EMAIL
        if recipient:
            background_tasks.add_task(deliver_comment_email, "commission", comment.id, recipient, order.order_number)
        return build_comment_response_for_order(comment)


def get_comment_and_latest_id_query(session: Session, order_number: str, comment_id: int):
    order_number = normalize_order_number(order_number)
    order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
    if order:
        comment = get_order_comment_or_404(session, order, comment_id)
        same_thread = CommissionComment.commission_request_id == order.id
    else:
        gallery_order = read_one(session, GalleryOrder, "select * from gallery_orders where order_number = :order_number", {"order_number": order_number})
        if gallery_order:
            comment = get_gallery_order_comment_or_404(session, gallery_order, comment_id)
            same_thread = GalleryOrderComment.gallery_order_id == gallery_order.id
        else:
            inquiry = read_one(session, GalleryInquiry, "select * from gallery_inquiries where order_number = :order_number", {"order_number": order_number})
            if not inquiry:
                raise HTTPException(status_code=404, detail="Order not found.")
            comment = get_gallery_inquiry_comment_or_404(session, inquiry, comment_id)
            same_thread = GalleryInquiryComment.gallery_inquiry_id == inquiry.id

    comments = type(comment).__table__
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


@router.post("/gallery/{item_id}/inquiries", response_model=CommissionOrderResponse)
def create_gallery_inquiry(item_id: int, payload: GalleryInquiryRequest) -> CommissionOrderResponse:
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
        refresh(session, inquiry)
        send_admin_submission_email(
            inquiry.order_number,
            submission_type="gallery inquiry",
            item_name=inquiry.item_title,
            customer=inquiry.customer_email,
            status=STATUS_INQUIRY,
        )
        return build_gallery_order_response(session, inquiry, viewer_is_admin=False)


@router.post("/gallery/{item_id}/checkout")
def create_gallery_checkout(item_id: int, payload: GalleryCheckoutRequest | None = None) -> dict[str, str]:
    with SessionLocal() as session:
        if not STRIPE_SECRET_KEY:
            raise HTTPException(status_code=400, detail="Stripe is not configured.")
        resume_key = gallery_checkout_resume_key(payload, f"gallery:{item_id}")
        item, checkout_url = get_gallery_item_for_checkout(session, item_id, resume_key)
        if checkout_url:
            return {"url": checkout_url}
        order_number = generate_order_number(session)
        checkout = begin_gallery_checkout(session, item=item, customer_email="", success_url=f"{PUBLIC_APP_BASE_URL.rstrip('/')}/order/{order_number}?checkout_session_id={{CHECKOUT_SESSION_ID}}", cancel_url=f"{PUBLIC_APP_BASE_URL.rstrip('/')}", metadata={"order_kind": "gallery", "order_number": order_number, "gallery_item_id": str(item.id)}, resume_key=resume_key)
        return {"url": checkout.url}


@router.post("/gallery-inquiries/{order_number}/checkout")
def create_gallery_inquiry_checkout(order_number: str, payload: GalleryCheckoutRequest | None = None) -> dict[str, str]:
    with SessionLocal() as session:
        inquiry = get_gallery_inquiry_or_404(session, order_number)
        if inquiry.is_paid:
            raise HTTPException(status_code=409, detail="This inquiry has already been paid.")
        if not inquiry.gallery_item_id:
            raise HTTPException(status_code=400, detail="This inquiry cannot be purchased.")
        if not STRIPE_SECRET_KEY:
            raise HTTPException(status_code=400, detail="Stripe is not configured.")
        resume_key = gallery_checkout_resume_key(payload, f"inquiry:{inquiry.order_number}")
        item, checkout_url = get_gallery_item_for_checkout(session, inquiry.gallery_item_id, resume_key)
        if checkout_url:
            return {"url": checkout_url}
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
def confirm_checkout(order_number: str, payload: CheckoutConfirmRequest) -> CommissionOrderResponse:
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
            complete_gallery_payment(session, gallery_order, checkout_session)
            return build_gallery_order_response(session, gallery_order, viewer_is_admin=False)
        order = get_order_or_404(session, order_number)
        complete_commission_payment(session, order, checkout_session)
        return build_order_response_for_request(session, order, viewer_is_admin=False)


@router.post("/orders/{order_number}/review", response_model=CommissionOrderResponse)
def submit_order_review(order_number: str, payload: ReviewRequest) -> CommissionOrderResponse:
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
        refresh(session, review)
        send_admin_review_email(customer_email, order_number, rating, body)
        if order_kind == "commission":
            return build_order_response_for_request(session, order, viewer_is_admin=False)
        return build_gallery_order_response(session, order, viewer_is_admin=False)


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request, stripe_signature: str | None = Header(default=None, alias="Stripe-Signature")) -> dict[str, bool]:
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
            complete_gallery_payment(session, order, checkout_session)
        return {"received": True}
    order_number = checkout_session.get("metadata", {}).get("order_number")
    checkout_session_id = checkout_session.get("id")
    if not order_number or not checkout_session_id:
        return {"received": True}

    order_number = normalize_order_number(order_number)
    with SessionLocal() as session:
        order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
        if order:
            complete_commission_payment(session, order, checkout_session)
    return {"received": True}


@router.post("/admin/orders/{order_number}/quote", response_model=CommissionOrderResponse)
def set_order_quote(order_number: str, payload: QuoteRequest, authorization: str | None = Header(default=None)) -> CommissionOrderResponse:
    order_number = normalize_order_number(order_number)
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        items = parse_quote_items(payload)
        order = read_one(session, CommissionRequest, "select * from commission_requests where order_number = :order_number", {"order_number": order_number})
        if order:
            if status_name(order) not in {STATUS_SUBMITTED, LEGACY_STATUS_SUBMITTED}:
                raise HTTPException(status_code=400, detail="Only submitted orders can be quoted.")
            order.quote_amount_cents = save_quote_items(session, order.order_number, items)
            order.status_id = get_status_by_name(session, STATUS_PAYMENT).id
            session.commit()
            refresh(session, order)
            send_order_status_email(order.customer_email, order.order_number, STATUS_PAYMENT)
            return build_order_response_for_request(session, order, viewer_is_admin=True)
        inquiry = get_gallery_inquiry_or_404(session, order_number)
        if inquiry.gallery_item_id is not None:
            lock_gallery_item(session, inquiry.gallery_item_id)
            refresh(session, inquiry)
        if (inquiry.status.name if inquiry.status else STATUS_INQUIRY) != STATUS_INQUIRY:
            raise HTTPException(status_code=400, detail="Only open inquiries can be quoted.")
        if load_quote_items(session, inquiry.order_number):
            raise HTTPException(status_code=400, detail="This quote has already been finalized.")
        inquiry.amount_cents = save_quote_items(session, inquiry.order_number, items)
        session.commit()
        refresh(session, inquiry)
        return build_gallery_order_response(session, inquiry, viewer_is_admin=True)


@router.post("/admin/orders/{order_number}/status", response_model=CommissionOrderResponse)
def update_order_status(order_number: str, payload: StatusUpdateRequest, authorization: str | None = Header(default=None)) -> CommissionOrderResponse:
    order_number = normalize_order_number(order_number)
    allowed_statuses = {STATUS_IN_PROGRESS, STATUS_SHIPPED, STATUS_DELIVERED}
    if payload.status not in allowed_statuses:
        raise HTTPException(status_code=400, detail="Unsupported status transition.")
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        order = get_order_record(session, order_number)
        if isinstance(order, CommissionRequest):
            current_status = status_name(order)
            expected_status = {STATUS_IN_PROGRESS: STATUS_SHIPPED, STATUS_SHIPPED: STATUS_DELIVERED, LEGACY_STATUS_IN_PROGRESS: STATUS_SHIPPED, LEGACY_STATUS_SHIPPED: STATUS_DELIVERED}.get(current_status)
            if payload.status != expected_status:
                raise HTTPException(status_code=400, detail="Order status can only advance after payment and in sequence.")
            if payload.status == STATUS_SHIPPED:
                order.tracking_link = (payload.tracking_link or "").strip() or None
                if not order.tracking_link:
                    raise HTTPException(status_code=400, detail="A tracking link is required before shipping.")
            order.status_id = get_status_by_name(session, payload.status).id
            session.commit()
            refresh(session, order)
            send_order_status_email(order.customer_email, order.order_number, payload.status, review_discount_offer=payload.status == STATUS_DELIVERED and review_discount_eligible(session, order.customer_email))
            return build_order_response_for_request(session, order, viewer_is_admin=True)
        gallery_order = order
        if not gallery_order.is_paid:
            raise HTTPException(status_code=400, detail="Gallery payment is still processing.")
        current_status = gallery_order.status.name if gallery_order.status else ""
        expected_status = {STATUS_ORDERED: STATUS_SHIPPED, STATUS_IN_PROGRESS: STATUS_SHIPPED, STATUS_SHIPPED: STATUS_DELIVERED, LEGACY_STATUS_IN_PROGRESS: STATUS_SHIPPED, LEGACY_STATUS_SHIPPED: STATUS_SHIPPED}.get(current_status)
        if payload.status != expected_status:
            raise HTTPException(status_code=400, detail="Order status can only advance after payment and in sequence.")
        if payload.status == STATUS_SHIPPED:
            gallery_order.tracking_link = (payload.tracking_link or "").strip() or None
            if not gallery_order.tracking_link:
                raise HTTPException(status_code=400, detail="A tracking link is required before shipping.")
        gallery_order.status_id = get_status_by_name(session, payload.status).id
        session.commit()
        refresh(session, gallery_order)
        send_order_status_email(gallery_order.customer_email, gallery_order.order_number, payload.status, review_discount_offer=payload.status == STATUS_DELIVERED and review_discount_eligible(session, gallery_order.customer_email))
        return build_gallery_order_response(session, gallery_order, viewer_is_admin=True)


@router.get("/admin/gallery", response_model=list[GalleryItemResponse])
def list_admin_gallery_items(authorization: str | None = Header(default=None)) -> list[GalleryItemResponse]:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        items = read_all(session, GalleryItem, "select * from gallery_items order by is_published desc, display_order asc, id asc")
        return [build_gallery_item_response(item) for item in items]


@router.post("/admin/gallery", response_model=GalleryItemResponse)
def create_gallery_item(
    title: str = Form(...),
    description: str = Form(...),
    price_amount: str = Form(default=""),
    files: list[UploadFile] | None = File(default=None),
    authorization: str | None = Header(default=None),
) -> GalleryItemResponse:
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        uploaded_files = files or []
        if not uploaded_files:
            raise HTTPException(status_code=400, detail="Choose at least one image before saving this gallery item.")
        if len(uploaded_files) > 5:
            raise HTTPException(status_code=400, detail="You can upload at most 5 gallery images.")
        if not AWS_REGION or not S3_BUCKET:
            raise HTTPException(status_code=400, detail="S3 upload is not configured.")
        client = get_s3_client()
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
        for index, upload in enumerate(uploaded_files, start=1):
            if not upload.content_type or not upload.content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail="Gallery uploads must be image files.")
            content = upload.file.read()
            if len(content) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Each gallery image must be 10MB or smaller.")
            content, filename, content_type = prepare_image_upload(content, upload.filename or "image", upload.content_type)
            key = f"gallery/{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{index}-{filename}"
            client.put_object(Bucket=S3_BUCKET, Key=key, Body=content, ContentType=content_type)
            image = GalleryItemImage(image_url="", s3_key=key, display_order=index * 10)
            item.images.append(image)
            if index == 1:
                item.image_url = ""
                item.s3_key = key
        session.add(item)
        session.commit()
        refresh(session, item)
        return build_gallery_item_response(item)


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
    with SessionLocal() as session:
        get_current_admin_user(session, authorization)
        item = read_one(session, GalleryItem, "select * from gallery_items where id = :id", {"id": item_id})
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
            if not AWS_REGION or not S3_BUCKET:
                raise HTTPException(status_code=400, detail="S3 upload is not configured.")
            client = get_s3_client()
            item.images.clear()
        for index, upload in enumerate(uploaded_files, start=1):
            if not upload.content_type or not upload.content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail="Gallery uploads must be image files.")
            content = upload.file.read()
            if len(content) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Each gallery image must be 10MB or smaller.")
            content, filename, content_type = prepare_image_upload(content, upload.filename or "image", upload.content_type)
            key = f"gallery/{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{index}-{filename}"
            client.put_object(Bucket=S3_BUCKET, Key=key, Body=content, ContentType=content_type)
            image = GalleryItemImage(image_url="", s3_key=key, display_order=index * 10)
            item.images.append(image)
        if not uploaded_files and existing_image_ids is not None:
            image_by_id = {image.id: image for image in item.images}
            if len(image_by_id) != len(existing_image_ids) or set(image_by_id) != set(existing_image_ids):
                raise HTTPException(status_code=400, detail="Image order does not match this gallery item.")
            item.images[:] = [image_by_id[image_id] for image_id in existing_image_ids]
            for index, image in enumerate(item.images, start=1):
                image.display_order = index * 10
        if not item.images:
            raise HTTPException(status_code=400, detail="Choose at least one image before saving this gallery item.")
        if uploaded_files:
            for index, image in enumerate(item.images, start=1):
                image.display_order = index * 10
        sync_gallery_cover_image(item)
        session.commit()
        refresh(session, item)
        return build_gallery_item_response(item)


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
