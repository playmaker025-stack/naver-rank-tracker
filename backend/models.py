from datetime import datetime
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
from backend.database import Base


class Store(Base):
    __tablename__ = "stores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    mall_name: Mapped[str] = mapped_column(String, nullable=False, comment="네이버 쇼핑 mallName (검색결과 매칭용)")
    store_url: Mapped[str] = mapped_column(String, nullable=False)
    telegram_chat_id: Mapped[str | None] = mapped_column(String, nullable=True, comment="스토어 전용 텔레그램 채팅 ID")
    telegram_token_key: Mapped[str | None] = mapped_column(String, nullable=True, comment="사용할 봇 토큰 env 변수명 (기본: TELEGRAM_BOT_TOKEN)")
    commerce_id_key: Mapped[str | None] = mapped_column(String, nullable=True, comment="커머스API Client ID env 변수명 (기본: NAVER_COMMERCE_CLIENT_ID)")
    commerce_secret_key: Mapped[str | None] = mapped_column(String, nullable=True, comment="커머스API Secret env 변수명 (기본: NAVER_COMMERCE_CLIENT_SECRET)")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    # cascade가 없으면 스토어 삭제 시 SQLAlchemy가 자식 상품의 store_id를 NULL로
    # 바꾸려 하고, 그 컬럼은 nullable=False라 커밋에서 IntegrityError가 난다.
    # 그래서 상품이 하나라도 있는 스토어는 삭제가 조용히 실패했다.
    products: Mapped[list["TrackedProduct"]] = relationship(
        back_populates="store", cascade="all, delete-orphan"
    )


class TrackedProduct(Base):
    __tablename__ = "tracked_products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    store_id: Mapped[int] = mapped_column(Integer, ForeignKey("stores.id"), nullable=False)
    naver_product_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    product_name: Mapped[str] = mapped_column(String, nullable=False, comment="앱 표시용 이름 (사용자 편집 가능)")
    naver_title: Mapped[str | None] = mapped_column(String, nullable=True, comment="마지막 수집 시 Naver API 반환 제목 (변경 감지 기준)")
    product_url: Mapped[str] = mapped_column(String, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # 트래픽 탭에 모아 볼 상품 표시. 별도 복사본을 만들지 않고 같은 레코드에 표시만
    # 하므로 원래 스토어 목록에도 그대로 남고, 순위 수집 요청도 늘지 않는다.
    is_traffic: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    store: Mapped["Store"] = relationship(back_populates="products")
    keywords: Mapped[list["ProductKeyword"]] = relationship(back_populates="product", cascade="all, delete-orphan")
    rank_history: Mapped[list["ProductRankHistory"]] = relationship(back_populates="product", cascade="all, delete-orphan")
    # 아래 세 이력 테이블은 tracked_products를 참조하면서 관계가 선언돼 있지 않았다.
    # 그래서 상품 삭제도 이력이 쌓인 상품에서는 FK 때문에 실패했다.
    # 자식 쪽에 부모 참조 속성이 없으므로 back_populates 없이 단방향으로 둔다.
    title_history: Mapped[list["ProductTitleHistory"]] = relationship(cascade="all, delete-orphan")
    tag_history: Mapped[list["ProductTagHistory"]] = relationship(cascade="all, delete-orphan")
    page_metrics: Mapped[list["ProductPageMetrics"]] = relationship(cascade="all, delete-orphan")


class ProductKeyword(Base):
    __tablename__ = "product_keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("tracked_products.id"), nullable=False)
    keyword: Mapped[str] = mapped_column(String, nullable=False)

    product: Mapped["TrackedProduct"] = relationship(back_populates="keywords")


class WatchKeyword(Base):
    __tablename__ = "watch_keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    keyword: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    top10_history: Mapped[list["KeywordTop10History"]] = relationship(back_populates="watch_keyword", cascade="all, delete-orphan")


class ProductRankHistory(Base):
    __tablename__ = "product_rank_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("tracked_products.id"), nullable=False)
    keyword: Mapped[str] = mapped_column(String, nullable=False)
    rank: Mapped[int | None] = mapped_column(
        Integer, nullable=True,
        comment="관측된 순위. None이면 max_observed_rank 밖 — 정확한 순위는 알 수 없음",
    )
    # rank=None이 '순위 없음'인지 '수집 실패'인지 구분되지 않아 생긴 필드.
    # 쇼핑검색 API 종료 전에는 100위까지 봤으나 지금은 통합검색 상한(25위)까지만
    # 보이므로, 관측 깊이를 함께 남겨야 과거·현재 데이터를 같은 의미로 읽을 수 있다.
    observation_status: Mapped[str | None] = mapped_column(
        String, nullable=True,
        comment="OBSERVED | NOT_OBSERVED_WITHIN_LIMIT (수집 실패 회차는 행을 쓰지 않음)",
    )
    max_observed_rank: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="이 회차에 관측 가능했던 최대 순위 (현재 25, 과거 100)",
    )
    collected_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    product: Mapped["TrackedProduct"] = relationship(back_populates="rank_history")


class SystemAlert(Base):
    __tablename__ = "system_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    type: Mapped[str] = mapped_column(String, nullable=False, comment="scraper_error | api_error")
    reason: Mapped[str] = mapped_column(String, nullable=False)
    keyword: Mapped[str | None] = mapped_column(String, nullable=True)
    is_dismissed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ProductTitleHistory(Base):
    """상품 제목 변경 이력."""
    __tablename__ = "product_title_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("tracked_products.id"), nullable=False, index=True)
    old_title: Mapped[str] = mapped_column(String, nullable=False)
    new_title: Mapped[str] = mapped_column(String, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class ProductTagHistory(Base):
    """상품 검색태그 변경 이력."""
    __tablename__ = "product_tag_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("tracked_products.id"), nullable=False, index=True)
    old_tags: Mapped[str] = mapped_column(String, nullable=False, comment="변경 전 태그 (쉼표 구분)")
    new_tags: Mapped[str] = mapped_column(String, nullable=False, comment="변경 후 태그 (쉼표 구분)")
    changed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class KeywordCompetitorSnapshot(Base):
    """키워드별 TOP20 경쟁사 스냅샷 — 수집마다 저장."""
    __tablename__ = "keyword_competitor_snapshots"
    __table_args__ = (
        Index("ix_kcs_keyword_collected_at", "keyword", "collected_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    keyword: Mapped[str] = mapped_column(String, nullable=False)
    collected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    search_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    naver_product_id: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str] = mapped_column(String, nullable=False, default="")
    mall_name: Mapped[str] = mapped_column(String, nullable=False, default="")
    price: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ProductPageMetrics(Base):
    """SmartStore 상품 페이지 스크래핑 결과 — 수집마다 저장."""
    __tablename__ = "product_page_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    product_id: Mapped[int] = mapped_column(Integer, ForeignKey("tracked_products.id"), nullable=False, index=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    review_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    wishlist_count: Mapped[int | None] = mapped_column(Integer, nullable=True)


class KeywordTop10History(Base):
    __tablename__ = "keyword_top10_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    watch_keyword_id: Mapped[int] = mapped_column(Integer, ForeignKey("watch_keywords.id"), nullable=False)
    rank: Mapped[int] = mapped_column(Integer, nullable=False)
    naver_product_id: Mapped[str] = mapped_column(String, nullable=False)
    product_name: Mapped[str] = mapped_column(String, nullable=False)
    mall_name: Mapped[str] = mapped_column(String, nullable=False)
    product_url: Mapped[str] = mapped_column(String, nullable=False)
    price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    watch_keyword: Mapped["WatchKeyword"] = relationship(back_populates="top10_history")
