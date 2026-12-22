from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


ROLE_CUSTOMER = "customer"
ROLE_ADMIN = "admin"
ROLE_NAMES = [ROLE_CUSTOMER, ROLE_ADMIN]

STATUS_SUBMITTED = "Submitted"
STATUS_PAYMENT = "Payment"
STATUS_IN_PROGRESS = "In Progress"
STATUS_SHIPPED = "Shipped"
STATUS_DELIVERED = "Delivered"
STATUS_INQUIRY = "Inquiry"
STATUS_ORDERED = "Ordered"
COMMISSION_STATUS_NAMES = [STATUS_SUBMITTED, STATUS_PAYMENT, STATUS_IN_PROGRESS, STATUS_SHIPPED, STATUS_DELIVERED, STATUS_INQUIRY, STATUS_ORDERED]


class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class CommissionStatusType(Base):
    __tablename__ = "commission_statuses"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class CommissionCategory(Base):
    __tablename__ = "commission_categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class ShippingAddressFields:
    shipping_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_line1: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_line2: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_city: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_state: Mapped[str | None] = mapped_column(String(255), nullable=True)
    shipping_postal_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shipping_country: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CommissionRequest(ShippingAddressFields, Base):
    __tablename__ = "commission_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(12), nullable=False, unique=True, index=True)
    customer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    customer_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    customer_phone: Mapped[str] = mapped_column(String(64), nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("commission_categories.id"), nullable=True, index=True)
    custom_category_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    medium: Mapped[str] = mapped_column(String(255), nullable=False)
    size: Mapped[str] = mapped_column(String(255), nullable=False)
    status_id: Mapped[int] = mapped_column(ForeignKey("commission_statuses.id"), nullable=False, index=True)
    quote_amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applied_review_discount_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stripe_checkout_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tracking_link: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    status: Mapped[CommissionStatusType] = relationship(lazy="raise")


class CommissionFile(Base):
    __tablename__ = "commission_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    commission_request_id: Mapped[int] = mapped_column(ForeignKey("commission_requests.id"), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    s3_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)


class OrderImage(Base):
    __tablename__ = "order_images"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    s3_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)


class CommissionComment(Base):
    __tablename__ = "commission_comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    commission_request_id: Mapped[int] = mapped_column(ForeignKey("commission_requests.id"), nullable=False, index=True)
    author_role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    email_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    author_role: Mapped[Role] = relationship(lazy="raise")


class GalleryItem(Base):
    __tablename__ = "gallery_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    image_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    s3_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    price_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_sold: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    reservation_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    reserved_checkout_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    images: Mapped[list["GalleryItemImage"]] = relationship(lazy="raise", back_populates="gallery_item", cascade="all, delete-orphan", order_by="GalleryItemImage.display_order")


class GalleryItemImage(Base):
    __tablename__ = "gallery_item_images"

    id: Mapped[int] = mapped_column(primary_key=True)
    gallery_item_id: Mapped[int] = mapped_column(ForeignKey("gallery_items.id"), nullable=False, index=True)
    image_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    s3_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    gallery_item: Mapped[GalleryItem] = relationship(lazy="raise", back_populates="images")


class GalleryPaymentFields(ShippingAddressFields):
    applied_review_discount_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_paid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    tracking_link: Mapped[str | None] = mapped_column(String(2048), nullable=True)


class GalleryOrder(GalleryPaymentFields, Base):
    __tablename__ = "gallery_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(12), nullable=False, unique=True, index=True)
    gallery_item_id: Mapped[int | None] = mapped_column(ForeignKey("gallery_items.id"), nullable=True, index=True)
    item_title: Mapped[str] = mapped_column(String(255), nullable=False)
    item_image_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    status_id: Mapped[int | None] = mapped_column(ForeignKey("commission_statuses.id"), nullable=True, index=True)
    customer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    customer_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    stripe_checkout_session_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    status: Mapped[CommissionStatusType | None] = relationship(lazy="raise")


class GalleryInquiry(GalleryPaymentFields, Base):
    __tablename__ = "gallery_inquiries"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(12), nullable=False, unique=True, index=True)
    gallery_item_id: Mapped[int | None] = mapped_column(ForeignKey("gallery_items.id"), nullable=True, index=True)
    item_title: Mapped[str] = mapped_column(String(255), nullable=False)
    item_image_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    amount_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status_id: Mapped[int] = mapped_column(ForeignKey("commission_statuses.id"), nullable=False, index=True)
    customer_name: Mapped[str] = mapped_column(String(255), nullable=False, default="Customer")
    customer_email: Mapped[str] = mapped_column(String(255), nullable=False, default="", index=True)
    stripe_checkout_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    status: Mapped[CommissionStatusType] = relationship(lazy="raise")


class GalleryInquiryComment(Base):
    __tablename__ = "gallery_inquiry_comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    gallery_inquiry_id: Mapped[int] = mapped_column(ForeignKey("gallery_inquiries.id"), nullable=False, index=True)
    author_role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    email_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    author_role: Mapped[Role] = relationship(lazy="raise")


class GalleryOrderComment(Base):
    __tablename__ = "gallery_order_comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    gallery_order_id: Mapped[int] = mapped_column(ForeignKey("gallery_orders.id"), nullable=False, index=True)
    author_role_id: Mapped[int] = mapped_column(ForeignKey("roles.id"), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    email_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    author_role: Mapped[Role] = relationship(lazy="raise")


class OrderQuoteItem(Base):
    __tablename__ = "order_quote_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class CustomerReview(Base):
    __tablename__ = "customer_reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(12), nullable=False, unique=True, index=True)
    order_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    customer_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    discount_awarded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    discount_code: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    stripe_promotion_code_id: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True, index=True)
    discount_redeemed_order_number: Mapped[str | None] = mapped_column(String(12), nullable=True, index=True)
    discount_redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
