from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, EmailStr, Field


def as_utc(value: datetime) -> datetime:
    # SQLite and legacy timezone-less columns return the stored UTC clock time.
    if value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


UtcDateTime = Annotated[datetime, AfterValidator(as_utc)]


def to_camel(value: str) -> str:
    parts = value.split("_")
    return parts[0] + "".join(part.capitalize() for part in parts[1:])


class DtoModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class GallerySummary(DtoModel):
    id: int
    title: str
    description: str
    image_url: str
    price_cents: int | None
    is_sold: bool
    is_published: bool
    display_order: int


class GalleryItemImageResponse(DtoModel):
    id: int
    image_url: str
    display_order: int


class GalleryItemResponse(GallerySummary):
    created_at: UtcDateTime
    updated_at: UtcDateTime
    images: list[GalleryItemImageResponse]


class CreatedOrderResponse(DtoModel):
    order_number: str


class UserResponse(DtoModel):
    id: int
    name: str
    email: str
    role: str
    created_at: UtcDateTime
    updated_at: UtcDateTime


class AuthResponse(DtoModel):
    token: str
    user: UserResponse


class LoginRequest(DtoModel):
    email: EmailStr
    password: str


class GalleryReorderRequest(DtoModel):
    ordered_ids: list[int]


class CategoryCreateRequest(DtoModel):
    name: str


class CategoryUpdateRequest(DtoModel):
    name: str
    is_archived: bool


class CategoryResponse(DtoModel):
    id: int
    name: str
    is_archived: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime


class CommissionFileResponse(DtoModel):
    id: int
    file_name: str
    file_url: str
    content_type: str
    size_bytes: int
    created_at: UtcDateTime


class CommissionCommentRequest(DtoModel):
    body: str


class GalleryInquiryRequest(DtoModel):
    customer_email: EmailStr
    body: str


class CommissionCommentResponse(DtoModel):
    id: int
    author_role: str
    body: str
    email_sent_at: UtcDateTime | None
    email_error: str | None
    created_at: UtcDateTime
    updated_at: UtcDateTime


class ReviewRequest(DtoModel):
    rating: int
    body: str


class ReviewResponse(DtoModel):
    id: int
    rating: int
    body: str
    discount_awarded: bool
    discount_code: str | None
    created_at: UtcDateTime
    updated_at: UtcDateTime


class AdminReviewResponse(DtoModel):
    id: int
    order_number: str
    order_kind: str
    customer_email: str
    rating: int
    body: str
    discount_awarded: bool
    discount_code: str | None
    stripe_promotion_code_id: str | None
    discount_redeemed_order_number: str | None
    discount_redeemed_at: UtcDateTime | None
    created_at: UtcDateTime
    updated_at: UtcDateTime


class PaginatedReviewsResponse(DtoModel):
    items: list[AdminReviewResponse]
    page: int
    page_size: int
    total: int


class QuoteItemRequest(DtoModel):
    label: str
    amount: str


class QuoteRequest(DtoModel):
    quote_amount: str | None = None
    items: list[QuoteItemRequest] = Field(default_factory=list)


class StatusUpdateRequest(DtoModel):
    status: str
    tracking_link: str | None = None


class GalleryCheckoutRequest(DtoModel):
    resume_token: UUID | None = None


class CheckoutConfirmRequest(DtoModel):
    checkout_session_id: str


class CommissionOrderSummaryResponse(DtoModel):
    order_number: str
    order_kind: str
    customer_name: str
    customer_email: str
    category_name: str
    status: str
    amount_cents: int | None
    can_open: bool
    created_at: UtcDateTime
    updated_at: UtcDateTime


class PaginatedOrdersResponse(DtoModel):
    items: list[CommissionOrderSummaryResponse]
    page: int
    page_size: int
    total: int


class QuoteItemResponse(DtoModel):
    id: int
    label: str
    amount_cents: int
    display_order: int


class OrderStatusResponse(DtoModel):
    status: str
    tracking_link: str | None
    updated_at: UtcDateTime


class OrderQuoteResponse(DtoModel):
    status: str
    quote_amount_cents: int
    payable_amount_cents: int
    quote_items: list[QuoteItemResponse]
    updated_at: UtcDateTime


class CommissionOrderResponse(DtoModel):
    order_kind: str
    order_number: str
    customer_name: str
    customer_email: str
    customer_phone: str
    gallery_item_id: int | None
    category_name: str
    category_id: int | None
    custom_category_name: str | None
    instructions: str
    medium: str
    size: str
    status: str
    quote_amount_cents: int | None
    payable_amount_cents: int | None
    applied_review_discount_cents: int
    shipping_name: str | None = None
    shipping_line1: str | None = None
    shipping_line2: str | None = None
    shipping_city: str | None = None
    shipping_state: str | None = None
    shipping_postal_code: str | None = None
    shipping_country: str | None = None
    payment_pending: bool
    purchased_by_another_buyer: bool = False
    tracking_link: str | None
    quote_items: list[QuoteItemResponse]
    created_at: UtcDateTime
    updated_at: UtcDateTime
    viewer_is_admin: bool
    files: list[CommissionFileResponse]
    review: ReviewResponse | None
    can_leave_review: bool
    review_discount_eligible: bool
    review_discount_available: bool
