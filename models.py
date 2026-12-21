"""
SQLAlchemy 2 Async declarative models for Telegram Email Image Delivery Bot.
Defines schemas and indexes for Orders, Images, Settings, AuthorizedUsers, ClientGroups, and Loaders tables
supporting two-group reply-based workflow, role-based user management, Group Category Routing (v1.2),
Multi Loader Approval System, and Category A Only Price Workflow with prompt & calculator tracking (v1.22.0).
"""

from datetime import datetime, timezone
from typing import List, Optional
from sqlalchemy import String, Integer, BigInteger, DateTime, ForeignKey, Index, Boolean, Numeric, UniqueConstraint, JSON
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Base model class."""
    pass


class Settings(Base):
    """
    Stores dynamic application settings and group configurations.
    Maintains a single record (id=1).
    source_group_id: Client Group ID (where customers send orders)
    delivery_group_id: Loader Group ID (where bot forwards orders & loaders reply)
    payment_review_group_id: Payment Review Group ID (for Category B orders)
    is_active: Master Bot ON/OFF state (default True)
    """

    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    source_group_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    source_group_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    delivery_group_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    delivery_group_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    payment_review_group_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    payment_review_group_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    def __repr__(self) -> str:
        return f"<Settings(id={self.id}, active={self.is_active}, client_group={self.source_group_id}, loader_group={self.delivery_group_id}, payment_group={self.payment_review_group_id})>"


class ClientGroup(Base):
    """
    Stores Client Group category assignments ('A' or 'B').
    Category A: Trusted Groups (Direct to Loader Group)
    Category B: Payment Required Groups (Forward to Payment Review Group)
    """

    __tablename__ = "client_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    group_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    category: Mapped[str] = mapped_column(String(10), nullable=False, default="A")  # 'A' or 'B'
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    def __repr__(self) -> str:
        return f"<ClientGroup(chat_id={self.chat_id}, category='{self.category}')>"


class Loader(Base):
    """
    Stores Loader Groups for Multi-Loader Category B approval system.
    """

    __tablename__ = "loaders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    loader_name: Mapped[str] = mapped_column(String(255), nullable=False)
    group_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    def __repr__(self) -> str:
        return f"<Loader(id={self.id}, name='{self.loader_name}', group_id={self.group_id})>"


class AuthorizedUser(Base):
    """
    Stores authorized users and their roles for permission enforcement.
    roles: 'admin' (Super Admin), 'delivery' (Delivery User)
    """

    __tablename__ = "authorized_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="delivery")  # 'admin' or 'delivery'
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    def __repr__(self) -> str:
        return f"<AuthorizedUser(id={self.id}, user_id={self.telegram_user_id}, role='{self.role}')>"


class CategoryAPrice(Base):
    """Persistent editable Category A CP price catalog (Normal and Double CP)."""

    __tablename__ = "category_a_prices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    package_type: Mapped[str] = mapped_column(String(20), nullable=False)
    package_key: Mapped[str] = mapped_column(String(50), nullable=False)
    price: Mapped[str] = mapped_column(String(50), nullable=False)


class CategoryAPriceAnnouncement(Base):
    """Persisted bonus account offers and delivery information for Category A."""
    __tablename__ = "category_a_price_announcement"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    bonus_offers: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    delivery_info: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class Order(Base):
    """
    Represents an Order record in the two-group reply-based workflow.
    Tracks client message, forwarded loader message, loader group ID, status, package details, category ('A'/'B'), price, price prompt msg ID, price msg ID, and stored image file_ids.
    """

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    package: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    client_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    original_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    loader_group_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    loader_message_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="Pending", index=True)  # Pending, Pending Approval, Pending Payment, Approved, Rejected, Delivered, Cancelled, Expired
    category: Mapped[Optional[str]] = mapped_column(String(10), nullable=True, default="A")  # 'A' or 'B'
    price: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    price_prompt_msg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    price_msg_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    media_group_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
        index=True
    )
    delivered_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        index=True
    )

    # Relationship to images ordered by position
    images: Mapped[List["Image"]] = relationship(
        "Image",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="Image.position"
    )

    # Category A package-level delivery and price tracking.
    packages: Mapped[List["OrderPackage"]] = relationship(
        "OrderPackage",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderPackage.position"
    )

    def __repr__(self) -> str:
        img_count = len(self.__dict__['images']) if 'images' in self.__dict__ else self.image_count
        return f"<Order(id={self.id}, email='{self.email}', category='{self.category}', price='{self.price}', status='{self.status}', images={img_count})>"


class OrderPackage(Base):
    """One independently priced and deliverable CP package within a Category A order."""

    __tablename__ = "order_packages"
    __table_args__ = (
        Index("idx_order_packages_order_status", "order_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    package_type: Mapped[str] = mapped_column(String(20), nullable=False)  # normal / double
    package_key: Mapped[str] = mapped_column(String(50), nullable=False)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    total_cp: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="Pending")  # Pending / Delivered
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    order: Mapped["Order"] = relationship("Order", back_populates="packages")

    def __repr__(self) -> str:
        return f"<OrderPackage(id={self.id}, order_id={self.order_id}, package='{self.display_name}', status='{self.status}')>"


class DeliveryBatch(Base):
    """A loader media upload awaiting package selection and confirmation."""
    __tablename__ = "delivery_batches"
    __table_args__ = (Index("idx_delivery_batches_order_state", "order_id", "state"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    image_ids: Mapped[List[int]] = mapped_column(JSON, nullable=False, default=list)
    selected_package_ids: Mapped[List[int]] = mapped_column(JSON, nullable=False, default=list)
    loader_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    loader_reply_msg_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="selecting")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    order: Mapped["Order"] = relationship("Order")


class Image(Base):
    """
    Represents an individual image stored within an order.
    Supports photos and photo documents. Stores telegram file_id only.
    """

    __tablename__ = "images"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    telegram_file_id: Mapped[str] = mapped_column(String(512), nullable=False)
    file_type: Mapped[str] = mapped_column(String(50), nullable=False, default="photo")  # 'photo' or 'document'
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Many-to-one relationship to Order
    order: Mapped["Image"] = relationship("Order", back_populates="images")

    def __repr__(self) -> str:
        return f"<Image(id={self.id}, order_id={self.order_id}, file_type='{self.file_type}', position={self.position})>"


class ClientLedger(Base):
    """Running Category A balance, maintained separately for each Client Group."""

    __tablename__ = "client_ledgers"

    client_chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    balance: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False, default=0)


class LedgerEntry(Base):
    """One immutable ledger posting per delivered Category A order."""

    __tablename__ = "ledger_entries"
    __table_args__ = (UniqueConstraint("order_id", name="uq_ledger_entries_order_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    client_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    balance_before: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    balance_after: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )


# Compound index for email + creation timestamp queries
Index("idx_orders_email_created_desc", Order.email, Order.created_at.desc())
