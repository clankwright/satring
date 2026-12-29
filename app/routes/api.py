import logging
import math
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

logger = logging.getLogger("satring.api")

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator
from sqlalchemy import case, or_, select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import (
    settings, MAX_NAME, MAX_URL, MAX_DESCRIPTION, MAX_OWNER_NAME,
    MAX_OWNER_CONTACT, MAX_LOGO_URL, MAX_REVIEWER_NAME, MAX_COMMENT, MAX_PRICING_SATS,
    MAX_X402_NETWORK, MAX_X402_ASSET, MAX_X402_PAY_TO, MAX_PRICING_USD,
    MAX_MPP_METHOD, MAX_MPP_REALM, MAX_MPP_CURRENCY,
    RATE_EDIT, RATE_DELETE, RATE_RECOVER, RATE_SEARCH_API,
    RATE_LIST_API, RATE_DETAIL_API, FREE_API_RESULTS_PER_DAY,
    payments_enabled,
)
from app.database import get_db
from app.payment import require_payment
from app.main import limiter
from app.models import Service, Category, Rating, RouteUsage, UsageDetail, AgentUsage, ProbeHistory, service_categories
from app.utils import generate_edit_token, hash_token, verify_edit_token, get_same_domain_services, domain_root, extract_domain, is_public_hostname, extract_email, send_verify_email, find_purged_service, find_existing_service, normalize_url, overwrite_purged_service, escape_like, normalize_protocol, protocol_filter, is_valid_protocol, VALID_PROTOCOLS, utc_now

router = APIRouter(tags=["API"])


# ---------------------------------------------------------------------------
# x-payment-info helpers (MPP discovery via OpenAPI)
# ---------------------------------------------------------------------------

_402_RESPONSE = {"description": "Payment Required (L402 / MPP / x402)"}

def _payment_extra(price_usd: str, description: str) -> dict:
    """Build openapi_extra with x-payment-info for a paid endpoint."""
    return {
        "x-payment-info": {
            "protocols": ["mpp", "x402"],
            "pricingMode": "fixed",
            "price": price_usd,
            "description": description,
        },
    }


def _free_extra() -> dict:
    """Mark an endpoint as free (no payment required)."""
    return {
        "x-payment-info": {
            "protocols": ["mpp", "x402"],
            "pricingMode": "fixed",
            "price": "0",
        },
    }


def _quota_extra(free_per_day: int, price_usd: str, description: str) -> dict:
    """Mark an endpoint with free tier + paid fallback."""
    return {
        "x-payment-info": {
            "protocols": ["mpp", "x402"],
            "pricingMode": "fixed",
            "price": price_usd,
            "description": f"Free tier: {free_per_day}/day per IP, then ${price_usd} per request",
        },
    }


# --- Daily free-result quota per IP ---
# Tracks how many service records each IP has received today.
# Resets automatically when the date rolls over.

from datetime import date as _date_type

_daily_quota: dict[str, int] = {}   # ip -> results returned
_quota_date: str = ""                # "YYYY-MM-DD" of current quota window


def _check_and_consume_quota(ip: str, count: int) -> int:
    """Return how many results this IP may still receive (0 = exhausted).
    Consumes up to `count` from the remaining allowance and returns the
    number actually granted.  Skipped when payments are in test-mode."""
    global _daily_quota, _quota_date

    if not payments_enabled():
        return count

    today = str(_date_type.today())
    if _quota_date != today:
        _daily_quota.clear()
        _quota_date = today

    used = _daily_quota.get(ip, 0)
    remaining = max(0, FREE_API_RESULTS_PER_DAY - used)
    granted = min(count, remaining)
    _daily_quota[ip] = used + granted
    return granted


# --- Pydantic Schemas ---

class CategoryOut(BaseModel):
    id: int
    name: str
    slug: str
    description: str

    model_config = {"from_attributes": True}


class RatingOut(BaseModel):
    id: int
    score: int
    comment: str
    reviewer_name: str
    created_at: datetime

    model_config = {"from_attributes": True}


class RatingCreate(BaseModel):
    score: int = Field(ge=1, le=5)
    # SECURITY: max_length limits prevent DB bloat and memory exhaustion (constants in config.py)
    comment: str = Field(default="", max_length=MAX_COMMENT)
    reviewer_name: str = Field(default="Anonymous", max_length=MAX_REVIEWER_NAME)


class ServiceOut(BaseModel):
    id: int
    name: str
    slug: str
    url: str
    description: str
    pricing_sats: int
    pricing_model: str
    protocol: str
    owner_name: str
    logo_url: str
    x402_network: str | None = None
    x402_asset: str | None = None
    x402_pay_to: str | None = None
    pricing_usd: str | None = None
    mpp_method: str | None = None
    mpp_realm: str | None = None
    mpp_currency: str | None = None
    avg_rating: float
    rating_count: int
    hit_count_30d: int = 0
    domain_verified: bool
    categories: list[CategoryOut]
    created_at: datetime

    model_config = {"from_attributes": True}


class ServiceListOut(BaseModel):
    services: list[ServiceOut]
    total: int
    page: int
    page_size: int


class ServiceSummary(BaseModel):
    """Thin service view for free tier. Shows what exists but not where/how to connect."""
    name: str
    slug: str
    protocol: str
    pricing_model: str
    pricing_sats: int
    pricing_usd: str | None = None
    avg_rating: float
    rating_count: int
    hit_count_30d: int = 0
    domain_verified: bool
    categories: list[CategoryOut]
    created_at: datetime

    model_config = {"from_attributes": True}


class ServiceListSummary(BaseModel):
    services: list[ServiceSummary]
    total: int
    page: int
    page_size: int


class ServiceCreate(BaseModel):
    # SECURITY: max_length limits prevent DB bloat and memory exhaustion (constants in config.py)
    name: str = Field(min_length=1, max_length=MAX_NAME)
    url: HttpUrl
    description: str = Field(default="", max_length=MAX_DESCRIPTION)
    pricing_sats: int = Field(default=0, ge=0, le=MAX_PRICING_SATS)
    pricing_model: str = Field(default="per-request", max_length=50)
    protocol: str = Field(default="L402", max_length=30)

    @field_validator("protocol")
    @classmethod
    def check_protocol(cls, v: str) -> str:
        if not is_valid_protocol(v):
            raise ValueError("protocol must be a '+'-joined combination of L402, x402, MPP")
        return v
    owner_name: str = Field(default="", max_length=MAX_OWNER_NAME)
    owner_contact: str = Field(default="", max_length=MAX_OWNER_CONTACT)
    logo_url: str = Field(default="", max_length=MAX_LOGO_URL)
    x402_network: str | None = Field(default=None, max_length=MAX_X402_NETWORK)
    x402_asset: str | None = Field(default=None, max_length=MAX_X402_ASSET)
    x402_pay_to: str | None = Field(default=None, max_length=MAX_X402_PAY_TO)
    pricing_usd: str | None = Field(default=None, max_length=MAX_PRICING_USD)
    mpp_method: str | None = Field(default=None, max_length=MAX_MPP_METHOD)
    mpp_realm: str | None = Field(default=None, max_length=MAX_MPP_REALM)
    mpp_currency: str | None = Field(default=None, max_length=MAX_MPP_CURRENCY)
    category_ids: list[int] = Field(default_factory=lambda: [], description="1–2 category IDs required")
    existing_edit_token: str | None = None

    # SECURITY: Reject non-http(s) schemes to prevent stored XSS via javascript:/data: URIs
    @field_validator("logo_url")
    @classmethod
    def check_logo_url_scheme(cls, v: str) -> str:
        if v and urlparse(v).scheme not in ("http", "https"):
            raise ValueError("logo_url must start with http:// or https://")
        return v

    @field_validator("category_ids")
    @classmethod
    def check_category_count(cls, v: list[int]) -> list[int]:
        if len(v) < 1 or len(v) > 2:
            raise ValueError("Select 1–2 categories")
        return v

    @model_validator(mode="after")
    def check_protocol_requires_fields(self):
        parts = self.protocol.split("+")
        if "x402" in parts:
            if not self.x402_pay_to:
                raise ValueError("x402_pay_to is required when protocol includes x402")
            if not self.x402_network:
                raise ValueError("x402_network is required when protocol includes x402")
            if not self.pricing_usd:
                raise ValueError("pricing_usd is required when protocol includes x402")
        if "MPP" in parts:
            if not self.mpp_method:
                raise ValueError("mpp_method is required when protocol includes MPP")
        # Clear sat pricing only when no Lightning-based protocol (L402 or MPP)
        if "L402" not in parts and "MPP" not in parts:
            self.pricing_sats = 0
            self.pricing_model = "per-request"
        return self


class ServiceCreateOut(ServiceOut):
    edit_token: str | None = None
    token_reused: bool = False


class ServiceUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    pricing_sats: int | None = None
    pricing_model: str | None = None
    protocol: str | None = None
    owner_name: str | None = None
    owner_contact: str | None = None
    logo_url: str | None = None
    x402_network: str | None = None
    x402_asset: str | None = None
    x402_pay_to: str | None = None
    pricing_usd: str | None = None
    mpp_method: str | None = None
    mpp_realm: str | None = None
    mpp_currency: str | None = None
    category_ids: list[int] | None = None

    @field_validator("protocol")
    @classmethod
    def check_protocol(cls, v: str | None) -> str | None:
        if v is not None and not is_valid_protocol(v):
            raise ValueError("protocol must be a '+'-joined combination of L402, x402, MPP")
        return v

    @field_validator("category_ids")
    @classmethod
    def check_category_count(cls, v: list[int] | None) -> list[int] | None:
        if v is not None and (len(v) < 1 or len(v) > 2):
            raise ValueError("Select 1–2 categories")
        return v


# --- Analytics Schemas ---


class LeaderboardEntry(BaseModel):
    name: str
    slug: str
    avg_rating: float
    rating_count: int
    pricing_sats: int

    model_config = {"from_attributes": True}


class CategoryStats(BaseModel):
    name: str
    slug: str
    service_count: int
    avg_rating: float
    avg_price_sats: float
    live_count: int


class HealthOverview(BaseModel):
    by_status: dict[str, int]
    live_percentage: float
    domain_verified_count: int
    domain_verified_percentage: float


class PricingStats(BaseModel):
    avg_sats: float
    median_sats: float
    min_sats: int
    max_sats: int
    free_count: int
    by_model: dict[str, int]
    by_protocol: dict[str, int]


class GrowthStats(BaseModel):
    services_added_last_7d: int
    services_added_last_30d: int
    ratings_added_last_7d: int
    ratings_added_last_30d: int
    newest_service: dict | None


class RouteHitStats(BaseModel):
    route: str
    total_hits: int
    unique_ips: int


class UsageTimeBucket(BaseModel):
    period: str       # ISO hour or date string
    total_hits: int


class SourceHits(BaseModel):
    total_24h: int
    total_7d: int
    total_30d: int
    unique_ips_24h: int
    unique_ips_7d: int
    unique_ips_30d: int
    top_routes_30d: list[RouteHitStats]
    hourly_24h: list[UsageTimeBucket]
    daily_30d: list[UsageTimeBucket]


class UsageStats(BaseModel):
    api: SourceHits
    web: SourceHits


class AgentClassStats(BaseModel):
    agent_class: str
    hits_30d: int
    unique_ips_30d: int


class AgentTrafficStats(BaseModel):
    by_class: list[AgentClassStats]
    missed_paths: list[RouteHitStats]


class AnalyticsResponse(BaseModel):
    generated_at: str
    total_services: int
    total_ratings: int
    total_categories: int
    health: HealthOverview
    pricing: PricingStats
    categories: list[CategoryStats]
    growth: GrowthStats
    top_rated: list[LeaderboardEntry]
    most_reviewed: list[LeaderboardEntry]
    recently_added: list[LeaderboardEntry]
    usage: UsageStats | None = None
    agent_traffic: AgentTrafficStats | None = None
    popularity: dict | None = None


# --- Reputation Schemas ---


class ServiceDetail(BaseModel):
    name: str
    slug: str
    url: str
    description: str
    pricing_sats: int
    pricing_model: str
    protocol: str
    owner_name: str
    logo_url: str
    x402_network: str | None = None
    x402_asset: str | None = None
    x402_pay_to: str | None = None
    pricing_usd: str | None = None
    mpp_method: str | None = None
    mpp_realm: str | None = None
    mpp_currency: str | None = None
    domain_verified: bool
    status: str
    last_probed_at: datetime | None
    dead_since: datetime | None
    categories: list[CategoryOut]
    created_at: datetime
    age_days: int


class RatingSummary(BaseModel):
    avg_rating: float
    rating_count: int
    distribution: dict[str, int]
    distribution_pct: dict[str, float]
    std_deviation: float
    sentiment_label: str


class MonthlyTrend(BaseModel):
    month: str
    count: int
    avg_score: float


class PeerEntry(BaseModel):
    name: str
    slug: str
    avg_rating: float
    rating_count: int


class PeerComparison(BaseModel):
    category_avg_rating: float
    category_avg_price_sats: float
    category_total_services: int
    rating_rank: int
    rating_percentile: float
    price_rank: int
    review_volume_rank: int
    peers_rated_higher: list[PeerEntry]
    peers_rated_lower: list[PeerEntry]


class ReviewActivity(BaseModel):
    first_review_at: datetime | None
    latest_review_at: datetime | None
    days_since_last_review: int | None
    unique_reviewers: int
    anonymous_count: int
    avg_comment_length: float
    reviews_with_comments: int
    reviews_without_comments: int


class ReputationResponse(BaseModel):
    generated_at: str
    service: ServiceDetail
    rating_summary: RatingSummary
    rating_trend: list[MonthlyTrend]
    peer_comparison: PeerComparison | None
    review_activity: ReviewActivity
    recent_reviews: list[RatingOut]


# --- Helpers ---

async def paginated_services(
    db: AsyncSession, query, page: int, page_size: int,
    request: Request | None = None,
) -> ServiceListSummary | ServiceListOut:
    count_q = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_q)).scalar() or 0

    offset = (page - 1) * page_size
    results = await db.execute(
        query.options(selectinload(Service.categories))
        .offset(offset).limit(page_size)
    )
    services = results.scalars().all()

    # Enforce daily free-result quota per IP; once exhausted, require payment
    paid = False
    if request is not None and services:
        ip = request.client.host if request.client else "unknown"
        granted = _check_and_consume_quota(ip, len(services))
        if granted == 0:
            await require_payment(
                request=request,
                amount_sats=settings.AUTH_PRICE_SATS,
                price_usd=settings.AUTH_PRICE_USD,
                memo=f"satring.com API access (free tier: {FREE_API_RESULTS_PER_DAY}/day)",
                db=db,
            )
            # Payment accepted; return full results
            granted = len(services)
            paid = True
        services = services[:granted]

    # Paid users get full ServiceOut; free tier gets thin ServiceSummary
    if paid or not payments_enabled():
        return ServiceListOut(
            services=[ServiceOut.model_validate(s) for s in services],
            total=total, page=page, page_size=page_size,
        )
    return ServiceListSummary(
        services=[ServiceSummary.model_validate(s) for s in services],
        total=total, page=page, page_size=page_size,
    )


async def get_service_or_404(db: AsyncSession, slug: str) -> Service:
    result = await db.execute(
        select(Service)
        .options(selectinload(Service.categories))
        .where(Service.slug == slug)
        .where(Service.status != "purged")
    )
    service = result.scalars().first()
    if not service:
        raise HTTPException(status_code=404, detail="Service not found")
    return service


def compute_median(values: list) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 0:
        return (s[mid - 1] + s[mid]) / 2.0
    return float(s[mid])


def std_deviation_from_dist(distribution: dict[int, int]) -> float:
    total = sum(distribution.values())
    if total == 0:
        return 0.0
    mean = sum(k * v for k, v in distribution.items()) / total
    variance = sum(v * (k - mean) ** 2 for k, v in distribution.items()) / total
    return round(math.sqrt(variance), 2)


def sentiment_label(avg: float, count: int) -> str:
    if count == 0:
        return "no_reviews"
    if avg >= 4.5:
        return "very_positive"
    if avg >= 3.5:
        return "positive"
    if avg >= 2.5:
        return "mixed"
    if avg >= 1.5:
        return "negative"
    return "very_negative"


# --- Shared data builders (used by both API and web routes) ---


async def build_analytics_data(db: AsyncSession) -> AnalyticsResponse:
    now = utc_now()

    # --- Totals ---
    total_services = (await db.execute(
        select(func.count(Service.id)).where(Service.status != "purged")
    )).scalar() or 0
    total_ratings = (await db.execute(
        select(func.count(Rating.id)).join(Service).where(Service.status != "purged")
    )).scalar() or 0
    total_categories = (await db.execute(
        select(func.count(Category.id))
    )).scalar() or 0

    # --- Health ---
    status_rows = (await db.execute(
        select(Service.status, func.count(Service.id))
        .where(Service.status != "purged")
        .group_by(Service.status)
    )).all()
    by_status = {row[0]: row[1] for row in status_rows}
    live_pct = round(by_status.get("live", 0) / total_services * 100, 1) if total_services else 0.0

    domain_verified_count = (await db.execute(
        select(func.count(Service.id))
        .where(Service.status != "purged")
        .where(Service.domain_verified == True)
    )).scalar() or 0
    domain_verified_pct = round(domain_verified_count / total_services * 100, 1) if total_services else 0.0

    # --- Pricing ---
    pricing_agg = (await db.execute(
        select(
            func.avg(Service.pricing_sats),
            func.min(Service.pricing_sats),
            func.max(Service.pricing_sats),
        ).where(Service.status != "purged")
    )).one()
    all_prices = (await db.execute(
        select(Service.pricing_sats).where(Service.status != "purged").order_by(Service.pricing_sats)
    )).scalars().all()
    free_count = (await db.execute(
        select(func.count(Service.id)).where(Service.status != "purged").where(Service.pricing_sats == 0)
    )).scalar() or 0
    by_model_rows = (await db.execute(
        select(Service.pricing_model, func.count(Service.id))
        .where(Service.status != "purged")
        .group_by(Service.pricing_model)
    )).all()
    by_protocol_rows = (await db.execute(
        select(Service.protocol, func.count(Service.id))
        .where(Service.status != "purged")
        .group_by(Service.protocol)
    )).all()

    # --- Categories ---
    cat_rows = (await db.execute(
        select(
            Category.name,
            Category.slug,
            func.count(Service.id),
            func.coalesce(func.avg(Service.avg_rating), 0.0),
            func.coalesce(func.avg(Service.pricing_sats), 0.0),
            func.sum(case((Service.status == "live", 1), else_=0)),
        )
        .join(service_categories, Category.id == service_categories.c.category_id)
        .join(Service, Service.id == service_categories.c.service_id)
        .where(Service.status != "purged")
        .group_by(Category.id)
        .order_by(func.count(Service.id).desc())
    )).all()

    # --- Growth ---
    seven_ago = now - timedelta(days=7)
    thirty_ago = now - timedelta(days=30)
    svc_7d = (await db.execute(
        select(func.count(Service.id)).where(Service.status != "purged").where(Service.created_at >= seven_ago)
    )).scalar() or 0
    svc_30d = (await db.execute(
        select(func.count(Service.id)).where(Service.status != "purged").where(Service.created_at >= thirty_ago)
    )).scalar() or 0
    rat_7d = (await db.execute(
        select(func.count(Rating.id)).join(Service).where(Service.status != "purged").where(Rating.created_at >= seven_ago)
    )).scalar() or 0
    rat_30d = (await db.execute(
        select(func.count(Rating.id)).join(Service).where(Service.status != "purged").where(Rating.created_at >= thirty_ago)
    )).scalar() or 0
    newest_row = (await db.execute(
        select(Service.name, Service.slug, Service.created_at)
        .where(Service.status != "purged")
        .order_by(Service.created_at.desc()).limit(1)
    )).first()

    # --- Leaderboards ---
    top_rated_rows = (await db.execute(
        select(Service).where(Service.status != "purged")
        .where(Service.rating_count >= 3)
        .order_by(Service.avg_rating.desc(), Service.rating_count.desc()).limit(10)
    )).scalars().all()
    most_reviewed_rows = (await db.execute(
        select(Service).where(Service.status != "purged")
        .where(Service.rating_count >= 1)
        .order_by(Service.rating_count.desc(), Service.avg_rating.desc()).limit(10)
    )).scalars().all()
    recently_added_rows = (await db.execute(
        select(Service).where(Service.status != "purged")
        .order_by(Service.created_at.desc()).limit(10)
    )).scalars().all()

    def _lb(s: Service) -> LeaderboardEntry:
        return LeaderboardEntry(
            name=s.name, slug=s.slug, avg_rating=s.avg_rating,
            rating_count=s.rating_count, pricing_sats=s.pricing_sats,
        )

    # --- Route Usage ---
    async def _source_hits(source: str) -> SourceHits:
        now_24h = now - timedelta(hours=24)
        now_7d = now - timedelta(days=7)

        # Totals and unique IPs by time window
        def _totals_query(since):
            return select(
                func.coalesce(func.sum(RouteUsage.hit_count), 0),
                func.coalesce(func.sum(RouteUsage.unique_ips), 0),
            ).where(
                RouteUsage.source == source,
                RouteUsage.hour >= since,
            )

        row_24h = (await db.execute(_totals_query(now_24h))).one()
        row_7d = (await db.execute(_totals_query(now_7d))).one()
        row_30d = (await db.execute(_totals_query(thirty_ago))).one()

        # Top 10 routes (30d)
        top_rows = (await db.execute(
            select(
                RouteUsage.route,
                func.sum(RouteUsage.hit_count).label("total"),
                func.sum(RouteUsage.unique_ips).label("ips"),
            )
            .where(RouteUsage.source == source)
            .where(RouteUsage.hour >= thirty_ago)
            .group_by(RouteUsage.route)
            .order_by(func.sum(RouteUsage.hit_count).desc())
            .limit(10)
        )).all()

        # Hourly hits (24h)
        hourly_rows = (await db.execute(
            select(
                RouteUsage.hour,
                func.sum(RouteUsage.hit_count).label("total"),
            )
            .where(RouteUsage.source == source)
            .where(RouteUsage.hour >= now_24h)
            .group_by(RouteUsage.hour)
            .order_by(RouteUsage.hour)
        )).all()

        # Daily hits (30d) using SQLite date()
        daily_rows = (await db.execute(
            select(
                func.date(RouteUsage.hour).label("day"),
                func.sum(RouteUsage.hit_count).label("total"),
            )
            .where(RouteUsage.source == source)
            .where(RouteUsage.hour >= thirty_ago)
            .group_by(func.date(RouteUsage.hour))
            .order_by(func.date(RouteUsage.hour))
        )).all()

        return SourceHits(
            total_24h=int(row_24h[0]),
            total_7d=int(row_7d[0]),
            total_30d=int(row_30d[0]),
            unique_ips_24h=int(row_24h[1]),
            unique_ips_7d=int(row_7d[1]),
            unique_ips_30d=int(row_30d[1]),
            top_routes_30d=[
                RouteHitStats(route=r[0], total_hits=int(r[1]), unique_ips=int(r[2]))
                for r in top_rows
            ],
            hourly_24h=[
                UsageTimeBucket(period=r[0].isoformat() if hasattr(r[0], 'isoformat') else str(r[0]), total_hits=int(r[1]))
                for r in hourly_rows
            ],
            daily_30d=[
                UsageTimeBucket(period=str(r[0]), total_hits=int(r[1]))
                for r in daily_rows
            ],
        )

    usage_stats = UsageStats(
        api=await _source_hits("api"),
        web=await _source_hits("web"),
    )

    # --- Agent Traffic ---
    agent_rows = (await db.execute(
        select(
            AgentUsage.agent_class,
            func.sum(AgentUsage.hit_count).label("total"),
            func.sum(AgentUsage.unique_ips).label("ips"),
        )
        .where(AgentUsage.hour >= thirty_ago)
        .group_by(AgentUsage.agent_class)
        .order_by(func.sum(AgentUsage.hit_count).desc())
    )).all()

    # Top missed discovery paths (source="miss")
    missed_rows = (await db.execute(
        select(
            RouteUsage.route,
            func.sum(RouteUsage.hit_count).label("total"),
            func.sum(RouteUsage.unique_ips).label("ips"),
        )
        .where(RouteUsage.source == "miss")
        .where(RouteUsage.hour >= thirty_ago)
        .group_by(RouteUsage.route)
        .order_by(func.sum(RouteUsage.hit_count).desc())
        .limit(20)
    )).all()

    agent_traffic = AgentTrafficStats(
        by_class=[
            AgentClassStats(agent_class=r[0], hits_30d=int(r[1]), unique_ips_30d=int(r[2]))
            for r in agent_rows
        ],
        missed_paths=[
            RouteHitStats(route=r[0], total_hits=int(r[1]), unique_ips=int(r[2]))
            for r in missed_rows
        ],
    )

    return AnalyticsResponse(
        generated_at=now.isoformat(),
        total_services=total_services,
        total_ratings=total_ratings,
        total_categories=total_categories,
        health=HealthOverview(
            by_status=by_status,
            live_percentage=live_pct,
            domain_verified_count=domain_verified_count,
            domain_verified_percentage=domain_verified_pct,
        ),
        pricing=PricingStats(
            avg_sats=round(float(pricing_agg[0] or 0), 1),
            median_sats=compute_median(all_prices),
            min_sats=pricing_agg[1] or 0,
            max_sats=pricing_agg[2] or 0,
            free_count=free_count,
            by_model={r[0]: r[1] for r in by_model_rows},
            by_protocol={r[0]: r[1] for r in by_protocol_rows},
        ),
        categories=[
            CategoryStats(
                name=r[0], slug=r[1], service_count=r[2],
                avg_rating=round(float(r[3]), 1),
                avg_price_sats=round(float(r[4]), 1),
                live_count=int(r[5] or 0),
            ) for r in cat_rows
        ],
        growth=GrowthStats(
            services_added_last_7d=svc_7d,
            services_added_last_30d=svc_30d,
            ratings_added_last_7d=rat_7d,
            ratings_added_last_30d=rat_30d,
            newest_service={
                "name": newest_row[0], "slug": newest_row[1],
                "created_at": newest_row[2].isoformat() if newest_row[2] else None,
            } if newest_row else None,
        ),
        top_rated=[_lb(s) for s in top_rated_rows],
        most_reviewed=[_lb(s) for s in most_reviewed_rows],
        recently_added=[_lb(s) for s in recently_added_rows],
        usage=usage_stats,
        agent_traffic=agent_traffic,
        popularity={
            "most_viewed_30d": [
                {"slug": s.slug, "name": s.name, "hits_30d": s.hit_count_30d}
                for s in (await db.execute(
                    select(Service).where(Service.status != "purged", Service.hit_count_30d > 0)
                    .order_by(Service.hit_count_30d.desc()).limit(10)
                )).scalars().all()
            ],
            "total_service_hits_30d": (await db.execute(
                select(func.coalesce(func.sum(Service.hit_count_30d), 0))
                .where(Service.status != "purged")
            )).scalar(),
        },
    )


async def build_reputation_data(db: AsyncSession, slug: str) -> ReputationResponse:
    service = await get_service_or_404(db, slug)
    now = utc_now()

    # --- Service detail ---
    created = service.created_at if service.created_at else now
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    age_days = (now - created).days
    service_detail = ServiceDetail(
        name=service.name, slug=service.slug, url=service.url,
        description=service.description, pricing_sats=service.pricing_sats,
        pricing_model=service.pricing_model, protocol=service.protocol,
        owner_name=service.owner_name, logo_url=service.logo_url,
        x402_network=service.x402_network, x402_asset=service.x402_asset,
        x402_pay_to=service.x402_pay_to, pricing_usd=service.pricing_usd,
        domain_verified=service.domain_verified, status=service.status,
        last_probed_at=service.last_probed_at, dead_since=service.dead_since,
        categories=[CategoryOut.model_validate(c) for c in service.categories],
        created_at=service.created_at, age_days=age_days,
    )

    # --- Rating distribution ---
    dist_result = await db.execute(
        select(Rating.score, func.count(Rating.id))
        .where(Rating.service_id == service.id)
        .group_by(Rating.score)
    )
    distribution = {i: 0 for i in range(1, 6)}
    for row in dist_result.all():
        distribution[row[0]] = row[1]
    total_ratings = sum(distribution.values())

    dist_pct = {
        str(k): round(v / total_ratings * 100, 1) if total_ratings else 0.0
        for k, v in distribution.items()
    }
    dist_str = {str(k): v for k, v in distribution.items()}

    rating_summary = RatingSummary(
        avg_rating=service.avg_rating,
        rating_count=service.rating_count,
        distribution=dist_str,
        distribution_pct=dist_pct,
        std_deviation=std_deviation_from_dist(distribution),
        sentiment_label=sentiment_label(service.avg_rating, service.rating_count),
    )

    # --- Monthly trend ---
    month_expr = func.to_char(Rating.created_at, 'YYYY-MM')
    trend_rows = (await db.execute(
        select(
            month_expr,
            func.count(Rating.id),
            func.avg(Rating.score),
        )
        .where(Rating.service_id == service.id)
        .group_by(month_expr)
        .order_by(month_expr)
    )).all()
    rating_trend = [
        MonthlyTrend(month=r[0], count=r[1], avg_score=round(float(r[2]), 1))
        for r in trend_rows
    ]

    # --- Peer comparison (based on first category) ---
    peer_comparison = None
    if service.categories:
        primary_cat = service.categories[0]
        peers = (await db.execute(
            select(Service)
            .join(service_categories)
            .where(service_categories.c.category_id == primary_cat.id)
            .where(Service.status != "purged")
        )).scalars().all()

        cat_total = len(peers)
        cat_avg_rating = round(sum(p.avg_rating for p in peers) / cat_total, 1) if cat_total else 0.0
        cat_avg_price = round(sum(p.pricing_sats for p in peers) / cat_total, 1) if cat_total else 0.0

        by_rating = sorted(peers, key=lambda p: (-p.avg_rating, -p.rating_count))
        rating_rank = next((i + 1 for i, p in enumerate(by_rating) if p.id == service.id), 0)
        rating_pctl = round((cat_total - rating_rank) / cat_total * 100, 1) if cat_total and rating_rank else 0.0

        by_price = sorted(peers, key=lambda p: p.pricing_sats)
        price_rank = next((i + 1 for i, p in enumerate(by_price) if p.id == service.id), 0)

        by_volume = sorted(peers, key=lambda p: -p.rating_count)
        volume_rank = next((i + 1 for i, p in enumerate(by_volume) if p.id == service.id), 0)

        higher = [
            PeerEntry(name=p.name, slug=p.slug, avg_rating=p.avg_rating, rating_count=p.rating_count)
            for p in by_rating if p.avg_rating > service.avg_rating and p.id != service.id
        ][:5]
        lower = [
            PeerEntry(name=p.name, slug=p.slug, avg_rating=p.avg_rating, rating_count=p.rating_count)
            for p in reversed(by_rating) if p.avg_rating < service.avg_rating and p.id != service.id
        ][:5]

        peer_comparison = PeerComparison(
            category_avg_rating=cat_avg_rating,
            category_avg_price_sats=cat_avg_price,
            category_total_services=cat_total,
            rating_rank=rating_rank,
            rating_percentile=rating_pctl,
            price_rank=price_rank,
            review_volume_rank=volume_rank,
            peers_rated_higher=higher,
            peers_rated_lower=lower,
        )

    # --- Review activity ---
    activity = (await db.execute(
        select(
            func.min(Rating.created_at),
            func.max(Rating.created_at),
            func.count(func.distinct(Rating.reviewer_name)),
        ).where(Rating.service_id == service.id)
    )).one()
    first_review = activity[0]
    latest_review = activity[1]
    unique_reviewers = activity[2] or 0

    anon_count = (await db.execute(
        select(func.count(Rating.id))
        .where(Rating.service_id == service.id)
        .where(Rating.reviewer_name == "Anonymous")
    )).scalar() or 0

    comment_agg = (await db.execute(
        select(
            func.avg(func.length(Rating.comment)),
            func.sum(case((Rating.comment != "", 1), else_=0)),
        ).where(Rating.service_id == service.id)
    )).one()
    avg_comment_len = round(float(comment_agg[0] or 0), 1)
    with_comments = int(comment_agg[1] or 0)

    review_activity = ReviewActivity(
        first_review_at=first_review,
        latest_review_at=latest_review,
        days_since_last_review=(now - (latest_review.replace(tzinfo=timezone.utc) if latest_review.tzinfo is None else latest_review)).days if latest_review else None,
        unique_reviewers=unique_reviewers,
        anonymous_count=anon_count,
        avg_comment_length=avg_comment_len,
        reviews_with_comments=with_comments,
        reviews_without_comments=total_ratings - with_comments,
    )

    # --- Recent reviews ---
    recent = await db.execute(
        select(Rating).where(Rating.service_id == service.id)
        .order_by(Rating.created_at.desc()).limit(20)
    )

    return ReputationResponse(
        generated_at=now.isoformat(),
        service=service_detail,
        rating_summary=rating_summary,
        rating_trend=rating_trend,
        peer_comparison=peer_comparison,
        review_activity=review_activity,
        recent_reviews=[RatingOut.model_validate(r) for r in recent.scalars().all()],
    )


# --- Service Analytics Schema ---


class ServiceAnalyticsResponse(BaseModel):
    generated_at: str
    service: dict
    health: dict
    probe_history: list
    pricing: dict
    traffic: dict | None = None


async def build_service_analytics(db: AsyncSession, slug: str) -> ServiceAnalyticsResponse:
    service = await get_service_or_404(db, slug)
    now = utc_now()

    total = service.total_checks or 0
    successful = service.successful_checks or 0
    uptime_pct = round((successful / total) * 100, 2) if total > 0 else None

    # Last 20 probe history entries
    history_result = await db.execute(
        select(ProbeHistory)
        .where(ProbeHistory.service_id == service.id)
        .order_by(ProbeHistory.probed_at.desc())
        .limit(20)
    )
    history_rows = history_result.scalars().all()

    # Traffic data from UsageDetail
    thirty_ago = now - timedelta(days=30)
    seven_ago = now - timedelta(days=7)
    traffic_total = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.hit_count), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value == service.slug)
    )).scalar()
    traffic_7d = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.hit_count), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value == service.slug,
               UsageDetail.hour >= seven_ago)
    )).scalar()
    traffic_30d = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.hit_count), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value == service.slug,
               UsageDetail.hour >= thirty_ago)
    )).scalar()
    unique_ips_30d = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.unique_ips), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value == service.slug,
               UsageDetail.hour >= thirty_ago)
    )).scalar()
    daily_rows = (await db.execute(
        select(
            func.date(UsageDetail.hour).label("day"),
            func.sum(UsageDetail.hit_count).label("hits"),
        )
        .where(UsageDetail.dimension == "slug", UsageDetail.value == service.slug,
               UsageDetail.hour >= thirty_ago)
        .group_by(func.date(UsageDetail.hour))
        .order_by(func.date(UsageDetail.hour))
    )).all()

    return ServiceAnalyticsResponse(
        generated_at=now.isoformat(),
        service={
            "slug": service.slug,
            "name": service.name,
            "url": service.url,
            "protocol": service.protocol,
            "status": service.status,
        },
        health={
            "uptime_pct": uptime_pct,
            "avg_latency_ms": service.avg_latency_ms,
            "total_checks": total,
            "successful_checks": successful,
            "last_probed_at": service.last_probed_at.isoformat() if service.last_probed_at else None,
        },
        probe_history=[
            {
                "probed_at": h.probed_at.isoformat() if h.probed_at else None,
                "status": h.status,
                "response_time_ms": h.response_time_ms,
                "status_code": h.status_code,
            }
            for h in history_rows
        ],
        pricing={
            "pricing_sats": service.pricing_sats,
            "pricing_usd": service.pricing_usd,
            "pricing_model": service.pricing_model,
        },
        traffic={
            "total_hits": int(traffic_total),
            "hits_7d": int(traffic_7d),
            "hits_30d": int(traffic_30d),
            "unique_ips_30d": int(unique_ips_30d),
            "daily_hits_30d": [
                {"date": str(r[0]), "hits": int(r[1])} for r in daily_rows
            ],
        },
    )


# --- Free Endpoints ---

# IMPORTANT: /services/bulk BEFORE /services/{slug}
@router.get("/services/bulk", response_model=list[ServiceOut],
             responses={402: _402_RESPONSE},
             openapi_extra=_payment_extra(settings.AUTH_BULK_PRICE_USD, "Bulk export all services"))
async def bulk_export(request: Request, db: AsyncSession = Depends(get_db)):
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_BULK_PRICE_SATS,
        price_usd=settings.AUTH_BULK_PRICE_USD,
        memo="satring.com bulk export",
        db=db,
    )
    result = await db.execute(
        select(Service).options(selectinload(Service.categories))
        .where(Service.status != "purged")
        .order_by(Service.id)
    )
    # PAYMENT-RESPONSE and Cache-Control are added by apply_paid_headers.
    return [ServiceOut.model_validate(s) for s in result.scalars().all()]


@router.get("/categories", response_model=list[CategoryOut],
             openapi_extra=_free_extra())
@limiter.limit(RATE_LIST_API)
async def list_categories(request: Request, db: AsyncSession = Depends(get_db)):
    """List all available categories with their IDs. Use these IDs in category_ids when submitting services."""
    result = await db.execute(select(Category).order_by(Category.id))
    return [CategoryOut.model_validate(c) for c in result.scalars().all()]


@router.get("/services", response_model=ServiceListSummary | ServiceListOut,
             responses={402: _402_RESPONSE},
             openapi_extra=_quota_extra(FREE_API_RESULTS_PER_DAY, settings.AUTH_PRICE_USD, "List services (summaries; pay for full details)"))
@limiter.limit(RATE_LIST_API)
async def list_services(
    request: Request,
    category: str | None = None,
    status: str | None = None,
    protocol: str | None = None,
    sort: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
):
    protocol = normalize_protocol(protocol)
    sort_map = {
        "top-rated": Service.avg_rating.desc(),
        "cheapest": Service.pricing_sats.asc(),
        "most-reviewed": Service.rating_count.desc(),
        "popular": Service.hit_count_30d.desc(),
    }
    order = sort_map.get(sort, Service.created_at.desc())
    query = select(Service).where(Service.status != "purged").order_by(order)
    if category:
        query = query.join(service_categories).join(Category).where(Category.slug == category)
    if status and status in ("unverified", "confirmed", "live", "down"):
        query = query.where(Service.status == status)
    if protocol:
        query = query.where(protocol_filter(Service.protocol, protocol))
    return await paginated_services(db, query, page, page_size, request=request)


@router.get("/services/{slug}", response_model=ServiceSummary | ServiceOut,
             responses={402: _402_RESPONSE},
             openapi_extra=_quota_extra(FREE_API_RESULTS_PER_DAY, settings.AUTH_PRICE_USD, "Get service summary (pay for full details with URL)"))
@limiter.limit(RATE_DETAIL_API)
async def get_service(request: Request, slug: str, db: AsyncSession = Depends(get_db)):
    service = await get_service_or_404(db, slug)
    # Enforce daily free-result quota per IP; once exhausted, require payment
    paid = False
    if payments_enabled():
        ip = request.client.host if request.client else "unknown"
        if _check_and_consume_quota(ip, 1) == 0:
            await require_payment(
                request=request,
                amount_sats=settings.AUTH_PRICE_SATS,
                price_usd=settings.AUTH_PRICE_USD,
                memo=f"satring.com API access (free tier: {FREE_API_RESULTS_PER_DAY}/day)",
                db=db,
            )
            paid = True
    # Paid users get full ServiceOut; free tier gets thin ServiceSummary
    if paid or not payments_enabled():
        return ServiceOut.model_validate(service)
    return ServiceSummary.model_validate(service)


@router.post("/services", response_model=ServiceCreateOut, status_code=201,
              responses={402: _402_RESPONSE},
              openapi_extra=_payment_extra(settings.AUTH_SUBMIT_PRICE_USD, "Submit a new service listing"))
async def create_service(request: Request, body: ServiceCreate = None, background_tasks: BackgroundTasks = None, db: AsyncSession = Depends(get_db)):
    # If no body and no payment headers, return 402 challenge (for protocol discovery probes)
    if body is None:
        await require_payment(
            request=request,
            amount_sats=settings.AUTH_SUBMIT_PRICE_SATS,
            price_usd=settings.AUTH_SUBMIT_PRICE_USD,
            memo="satring.com service submission",
            db=db,
            commit=False,
        )
        raise HTTPException(status_code=422, detail="Request body required")
    url_str = normalize_url(str(body.url))
    client_ip = request.client.host if request.client else "unknown"
    logger.info(
        "API SUBMIT name=%r url=%r protocol=%s categories=%s "
        "pricing_sats=%s owner=%r contact=%r ip=%s",
        body.name, url_str, body.protocol, body.category_ids,
        body.pricing_sats, body.owner_name, body.owner_contact, client_ip,
    )

    # Reject duplicate URLs BEFORE payment gate so clients don't pay for a rejected submission
    existing = await find_existing_service(db, url_str)
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"A service with this URL already exists: /services/{existing.slug}",
        )

    await require_payment(
        request=request,
        amount_sats=settings.AUTH_SUBMIT_PRICE_SATS,
        price_usd=settings.AUTH_SUBMIT_PRICE_USD,
        memo="satring.com service submission",
        db=db,
        commit=False,
    )

    from app.utils import unique_slug
    slug = await unique_slug(db, body.name)

    # Fetch same-domain services (used for token reuse + auto-verify)
    domain_services = await get_same_domain_services(db, url_str)

    # Check if existing token matches a same-domain service
    token_reused = False
    if body.existing_edit_token:
        for ds in domain_services:
            if ds.edit_token_hash and verify_edit_token(body.existing_edit_token, ds.edit_token_hash):
                token_reused = True
                break

    if token_reused:
        edit_token = body.existing_edit_token
        edit_token_hash = ds.edit_token_hash
    else:
        edit_token = generate_edit_token()
        edit_token_hash = hash_token(edit_token)

    # Auto-verify if any same-domain service is already verified
    auto_verified = False
    inherited_challenge = None
    for ds in domain_services:
        if ds.domain_verified:
            auto_verified = True
            inherited_challenge = ds.domain_challenge
            break

    # Check for purged service with the same URL — overwrite instead of creating new
    purged = await find_purged_service(db, url_str)
    if purged:
        await overwrite_purged_service(
            db, purged,
            name=body.name, slug=slug, description=body.description,
            pricing_sats=body.pricing_sats, pricing_model=body.pricing_model,
            protocol=body.protocol, owner_name=body.owner_name,
            owner_contact=body.owner_contact, logo_url=body.logo_url,
            edit_token_hash=edit_token_hash,
            category_ids=body.category_ids,
            domain_verified=auto_verified,
            domain_challenge=inherited_challenge,
            x402_network=body.x402_network, x402_asset=body.x402_asset,
            x402_pay_to=body.x402_pay_to, pricing_usd=body.pricing_usd,
            mpp_method=body.mpp_method, mpp_realm=body.mpp_realm,
            mpp_currency=body.mpp_currency,
        )
        service = purged
    else:
        service = Service(
            name=body.name, slug=slug, url=url_str, description=body.description,
            pricing_sats=body.pricing_sats, pricing_model=body.pricing_model,
            protocol=body.protocol, owner_name=body.owner_name,
            owner_contact=body.owner_contact, logo_url=body.logo_url,
            x402_network=body.x402_network, x402_asset=body.x402_asset,
            x402_pay_to=body.x402_pay_to, pricing_usd=body.pricing_usd,
            mpp_method=body.mpp_method, mpp_realm=body.mpp_realm,
            mpp_currency=body.mpp_currency,
            edit_token_hash=edit_token_hash,
            domain_verified=auto_verified,
            domain_challenge=inherited_challenge,
        )
        if body.category_ids:
            cats = (await db.execute(
                select(Category).where(Category.id.in_(body.category_ids))
            )).scalars().all()
            service.categories = list(cats)
        db.add(service)

    try:
        await db.commit()
    except Exception:
        logger.exception("API SUBMIT FAILED commit for name=%r url=%r ip=%s", body.name, url_str, client_ip)
        raise
    logger.info("API SUBMIT OK slug=%s id=%s url=%r ip=%s", service.slug, service.id, url_str, client_ip)
    await db.refresh(service)
    result = await db.execute(
        select(Service).options(selectinload(Service.categories)).where(Service.id == service.id)
    )
    out = ServiceCreateOut.model_validate(result.scalars().first())
    out.edit_token = edit_token
    out.token_reused = token_reused

    # Send verification instructions if owner_contact contains an email
    email = extract_email(body.owner_contact or "")
    if email and not auto_verified:
        domain = extract_domain(url_str)
        background_tasks.add_task(send_verify_email, email, service.slug, domain)

    return out


@router.patch("/services/{slug}", response_model=ServiceOut,
              openapi_extra=_free_extra())
@limiter.limit(RATE_EDIT)
async def update_service(
    request: Request,
    slug: str,
    body: ServiceUpdate,
    x_edit_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    service = await get_service_or_404(db, slug)
    if not service.edit_token_hash or not verify_edit_token(x_edit_token, service.edit_token_hash):
        raise HTTPException(status_code=403, detail="Invalid edit token")

    for field in ("name", "description", "pricing_sats", "pricing_model", "protocol", "owner_name", "owner_contact", "logo_url", "x402_network", "x402_asset", "x402_pay_to", "pricing_usd", "mpp_method", "mpp_realm", "mpp_currency"):
        value = getattr(body, field)
        if value is not None:
            setattr(service, field, value)

    parts = service.protocol.split("+")
    # Validate x402 fields are present when protocol includes x402
    if "x402" in parts:
        if not service.x402_pay_to:
            raise HTTPException(status_code=422, detail="x402_pay_to is required when protocol includes x402")
        if not service.x402_network:
            raise HTTPException(status_code=422, detail="x402_network is required when protocol includes x402")
        if not service.pricing_usd:
            raise HTTPException(status_code=422, detail="pricing_usd is required when protocol includes x402")
    # Validate MPP fields when protocol includes MPP
    if "MPP" in parts:
        if not service.mpp_method:
            raise HTTPException(status_code=422, detail="mpp_method is required when protocol includes MPP")

    # Clear sat pricing only when no Lightning-based protocol (L402 or MPP)
    if "L402" not in parts and "MPP" not in parts:
        service.pricing_sats = 0
        service.pricing_model = "per-request"

    if body.category_ids is not None:
        cats = (await db.execute(
            select(Category).where(Category.id.in_(body.category_ids))
        )).scalars().all()
        service.categories = list(cats)

    await db.commit()
    result = await db.execute(
        select(Service).options(selectinload(Service.categories)).where(Service.id == service.id)
    )
    return ServiceOut.model_validate(result.scalars().first())


@router.delete("/services/{slug}",
               openapi_extra=_free_extra())
@limiter.limit(RATE_DELETE)
async def delete_service(
    request: Request,
    slug: str,
    x_edit_token: str = Header(...),
    db: AsyncSession = Depends(get_db),
):
    service = await get_service_or_404(db, slug)
    if not service.edit_token_hash or not verify_edit_token(x_edit_token, service.edit_token_hash):
        raise HTTPException(status_code=403, detail="Invalid edit token")

    await db.delete(service)
    await db.commit()
    return {"deleted": slug}


@router.post("/services/{slug}/recover/generate",
              openapi_extra=_free_extra())
@limiter.limit(RATE_RECOVER)
async def api_recover_generate(request: Request, slug: str, db: AsyncSession = Depends(get_db)):
    service = await get_service_or_404(db, slug)
    challenge = secrets.token_hex(32)
    service.domain_challenge = challenge
    service.domain_challenge_expires_at = utc_now() + timedelta(minutes=30)
    await db.commit()
    return {
        "challenge": challenge,
        "verify_url": f"{domain_root(service.url)}/.well-known/satring-verify",
        "expires_in_minutes": 30,
    }


@router.post("/services/{slug}/recover/verify",
              openapi_extra=_free_extra())
@limiter.limit(RATE_RECOVER)
async def api_recover_verify(request: Request, slug: str, db: AsyncSession = Depends(get_db)):
    service = await get_service_or_404(db, slug)
    expires = service.domain_challenge_expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if (
        not service.domain_challenge
        or not expires
        or expires <= utc_now()
    ):
        raise HTTPException(status_code=400, detail="No active challenge or challenge expired")

    verify_url = f"{domain_root(service.url)}/.well-known/satring-verify"

    # SECURITY: Block SSRF — prevent server from fetching internal/private IPs
    hostname = extract_domain(service.url)
    if not hostname or not is_public_hostname(hostname):
        raise HTTPException(status_code=400, detail="Cannot verify domain: hostname resolves to a private or unreachable address")

    try:
        async with httpx.AsyncClient(timeout=10) as http:
            resp = await http.get(verify_url)
        fetched = resp.text.strip()
    except Exception:
        raise HTTPException(status_code=502, detail=f"Could not reach {verify_url}")

    if fetched != service.domain_challenge:
        raise HTTPException(status_code=403, detail="Challenge code does not match")

    new_token = generate_edit_token()
    new_hash = hash_token(new_token)
    domain_services = await get_same_domain_services(db, service.url)
    for ds in domain_services:
        ds.edit_token_hash = new_hash
        ds.domain_verified = True
        ds.domain_challenge = service.domain_challenge
    service.edit_token_hash = new_hash
    service.domain_verified = True
    await db.commit()
    return {
        "edit_token": new_token,
        "affected_services": [ds.slug for ds in domain_services],
    }


@router.get("/search", response_model=ServiceListSummary | ServiceListOut,
             responses={402: _402_RESPONSE},
             openapi_extra=_quota_extra(FREE_API_RESULTS_PER_DAY, settings.AUTH_PRICE_USD, "Search services (summaries; pay for full details)"))
@limiter.limit(RATE_SEARCH_API)
async def search_services(
    request: Request,
    q: str = "",
    status: str | None = None,
    protocol: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=20),
    db: AsyncSession = Depends(get_db),
):
    protocol = normalize_protocol(protocol)
    query = select(Service).where(Service.status != "purged").order_by(Service.created_at.desc())
    if q.strip():
        # SECURITY: escape LIKE wildcards so user input is matched literally
        pattern = f"%{escape_like(q.strip())}%"
        query = query.where(Service.name.ilike(pattern, escape="\\") | Service.description.ilike(pattern, escape="\\"))
    if status and status in ("unverified", "confirmed", "live", "down"):
        query = query.where(Service.status == status)
    if protocol:
        query = query.where(protocol_filter(Service.protocol, protocol))
    return await paginated_services(db, query, page, page_size, request=request)


@router.get("/services/{slug}/ratings", response_model=list[RatingOut],
             openapi_extra=_free_extra())
@limiter.limit(RATE_DETAIL_API)
async def list_ratings(
    request: Request,
    slug: str,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    service = await get_service_or_404(db, slug)
    result = await db.execute(
        select(Rating).where(Rating.service_id == service.id)
        .order_by(Rating.created_at.desc())
        .offset(offset).limit(limit)
    )
    return [RatingOut.model_validate(r) for r in result.scalars().all()]


@router.post("/services/{slug}/ratings", response_model=RatingOut, status_code=201,
              responses={402: _402_RESPONSE},
              openapi_extra=_payment_extra(settings.AUTH_REVIEW_PRICE_USD, "Submit a rating"))
async def create_rating(request: Request, slug: str, body: RatingCreate = None, db: AsyncSession = Depends(get_db)):
    # If no body and no payment headers, return 402 challenge (for protocol discovery probes)
    if body is None:
        await require_payment(
            request=request,
            amount_sats=settings.AUTH_REVIEW_PRICE_SATS,
            price_usd=settings.AUTH_REVIEW_PRICE_USD,
            memo="satring.com review submission",
            db=db,
            commit=False,
        )
        raise HTTPException(status_code=422, detail="Request body required")
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_REVIEW_PRICE_SATS,
        price_usd=settings.AUTH_REVIEW_PRICE_USD,
        memo="satring.com review submission",
        db=db,
        commit=False,
    )
    service = await get_service_or_404(db, slug)
    rating = Rating(
        service_id=service.id,
        score=body.score,
        comment=body.comment,
        reviewer_name=body.reviewer_name or "Anonymous",
    )
    db.add(rating)
    await db.flush()

    avg_result = await db.execute(
        select(func.avg(Rating.score), func.count(Rating.id))
        .where(Rating.service_id == service.id)
    )
    avg_row = avg_result.one()
    service.avg_rating = round(float(avg_row[0]), 1)
    service.rating_count = avg_row[1]
    await db.commit()
    return RatingOut.model_validate(rating)


# --- Premium Endpoints (L402/MPP/x402-gated) ---

@router.get("/analytics", response_model=AnalyticsResponse,
             responses={402: _402_RESPONSE},
             openapi_extra=_payment_extra(settings.AUTH_ANALYTICS_PRICE_USD, "Directory analytics"))
async def analytics(request: Request, db: AsyncSession = Depends(get_db)):
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_ANALYTICS_PRICE_SATS,
        price_usd=settings.AUTH_ANALYTICS_PRICE_USD,
        memo="satring.com analytics access",
        db=db,
    )
    return await build_analytics_data(db)


@router.get("/services/{slug}/reputation", response_model=ReputationResponse,
             responses={402: _402_RESPONSE},
             openapi_extra=_payment_extra(settings.AUTH_REPUTATION_PRICE_USD, "Service reputation report"))
async def reputation(request: Request, slug: str, db: AsyncSession = Depends(get_db)):
    await get_service_or_404(db, slug)  # before taking payment
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_REPUTATION_PRICE_SATS,
        price_usd=settings.AUTH_REPUTATION_PRICE_USD,
        memo="satring.com reputation lookup",
        db=db,
    )
    return await build_reputation_data(db, slug)


@router.get("/services/{slug}/analytics", response_model=ServiceAnalyticsResponse,
             responses={402: _402_RESPONSE},
             openapi_extra=_payment_extra(settings.AUTH_SERVICE_ANALYTICS_PRICE_USD, "Per-service health analytics"))
async def service_analytics(request: Request, slug: str, db: AsyncSession = Depends(get_db)):
    await get_service_or_404(db, slug)  # before taking payment
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_SERVICE_ANALYTICS_PRICE_SATS,
        price_usd=settings.AUTH_SERVICE_ANALYTICS_PRICE_USD,
        memo="satring.com service health analytics",
        db=db,
    )
    return await build_service_analytics(db, slug)


@router.get("/services/{slug}/audience",
             responses={402: _402_RESPONSE},
             openapi_extra=_payment_extra(settings.AUTH_OWNER_AUDIENCE_PRICE_USD,
                                         "Per-service audience analytics (geo, agent breakdown)"))
async def service_audience(request: Request, slug: str, db: AsyncSession = Depends(get_db)):
    """Audience analytics for a single service: geo distribution, agent vs human, source split."""
    service = await get_service_or_404(db, slug)
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_OWNER_AUDIENCE_PRICE_SATS,
        price_usd=settings.AUTH_OWNER_AUDIENCE_PRICE_USD,
        memo=f"satring.com audience analytics ({slug})",
        db=db,
    )

    from app.audience import extract_audience_for_slugs, batch_geolocate, build_geo_summary

    audience = extract_audience_for_slugs([slug], days=30)
    top_ips = [ip for ip, _ in audience["ip_hit_counts"].most_common(200)]
    geo_results = await batch_geolocate(top_ips)
    geo_summary = build_geo_summary(geo_results)

    return {
        "generated_at": utc_now().isoformat(),
        "service": {"slug": service.slug, "name": service.name},
        "unique_ips_30d": len(audience["unique_ips"]),
        "agent_breakdown": audience["agent_breakdown"],
        "source_breakdown": audience["source_breakdown"],
        "geo": geo_summary,
    }


# --- Owner Analytics Endpoints ---


class OwnerServiceHits(BaseModel):
    slug: str
    name: str
    hit_count_30d: int
    hit_count_7d: int
    status: str


class OwnerTrafficResponse(BaseModel):
    generated_at: str
    domain: str
    service_count: int
    total_hits: int
    hits_7d: int
    hits_30d: int
    unique_ips_30d: int
    services: list[OwnerServiceHits]
    daily_hits_30d: list[dict]


class OwnerAudienceResponse(BaseModel):
    generated_at: str
    domain: str
    services: list[dict]
    source_breakdown: dict
    agent_breakdown: dict | None = None
    top_routes_30d: list[dict]
    daily_unique_ips_30d: list[dict]
    geo: dict | None = None


async def _verify_owner_token(request: Request, services: list) -> None:
    """Verify X-Edit-Token matches any service on this domain. Skipped in test mode."""
    if not payments_enabled():
        return
    token = request.headers.get("X-Edit-Token", "")
    if not token:
        raise HTTPException(403, "X-Edit-Token header required for owner analytics")
    verified = any(
        s.edit_token_hash and verify_edit_token(token, s.edit_token_hash)
        for s in services
    )
    if not verified:
        raise HTTPException(403, "Invalid X-Edit-Token for this domain")


@router.get("/owner/{domain}/traffic", response_model=OwnerTrafficResponse,
             openapi_extra=_free_extra())
@limiter.limit("6/minute")
async def owner_traffic(
    request: Request,
    domain: str,
    db: AsyncSession = Depends(get_db),
):
    """Aggregated traffic across all services for a domain. Requires owner X-Edit-Token."""
    services = await get_same_domain_services(db, f"https://{domain}")
    if not services:
        raise HTTPException(404, "No services found for this domain")

    await _verify_owner_token(request, services)

    now = utc_now()
    seven_ago = now - timedelta(days=7)
    thirty_ago = now - timedelta(days=30)
    slugs = [s.slug for s in services]

    total_hits = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.hit_count), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value.in_(slugs))
    )).scalar()
    hits_7d = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.hit_count), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value.in_(slugs),
               UsageDetail.hour >= seven_ago)
    )).scalar()
    hits_30d = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.hit_count), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value.in_(slugs),
               UsageDetail.hour >= thirty_ago)
    )).scalar()
    unique_ips_30d = (await db.execute(
        select(func.coalesce(func.sum(UsageDetail.unique_ips), 0))
        .where(UsageDetail.dimension == "slug", UsageDetail.value.in_(slugs),
               UsageDetail.hour >= thirty_ago)
    )).scalar()

    daily_rows = (await db.execute(
        select(
            func.date(UsageDetail.hour).label("day"),
            func.sum(UsageDetail.hit_count).label("hits"),
        )
        .where(UsageDetail.dimension == "slug", UsageDetail.value.in_(slugs),
               UsageDetail.hour >= thirty_ago)
        .group_by(func.date(UsageDetail.hour))
        .order_by(func.date(UsageDetail.hour))
    )).all()

    return OwnerTrafficResponse(
        generated_at=now.isoformat(),
        domain=domain,
        service_count=len(services),
        total_hits=int(total_hits),
        hits_7d=int(hits_7d),
        hits_30d=int(hits_30d),
        unique_ips_30d=int(unique_ips_30d),
        services=[
            OwnerServiceHits(
                slug=s.slug, name=s.name,
                hit_count_30d=s.hit_count_30d or 0,
                hit_count_7d=s.hit_count_7d or 0,
                status=s.status,
            ) for s in services
        ],
        daily_hits_30d=[{"date": str(r[0]), "hits": int(r[1])} for r in daily_rows],
    )


@router.get("/owner/{domain}/audience", response_model=OwnerAudienceResponse,
             responses={402: _402_RESPONSE},
             openapi_extra=_payment_extra(settings.AUTH_OWNER_AUDIENCE_PRICE_USD,
                                         "Owner audience analytics (requires X-Edit-Token)"))
@limiter.limit("6/minute")
async def owner_audience(
    request: Request,
    domain: str,
    db: AsyncSession = Depends(get_db),
):
    """Detailed audience analytics for a domain's services. Requires owner token + payment."""
    services = await get_same_domain_services(db, f"https://{domain}")
    if not services:
        raise HTTPException(404, "No services found for this domain")

    await _verify_owner_token(request, services)
    await require_payment(
        request=request,
        amount_sats=settings.AUTH_OWNER_AUDIENCE_PRICE_SATS,
        price_usd=settings.AUTH_OWNER_AUDIENCE_PRICE_USD,
        memo=f"satring.com owner audience analytics ({domain})",
        db=db,
    )

    now = utc_now()
    thirty_ago = now - timedelta(days=30)
    slugs = [s.slug for s in services]

    # Source breakdown from RouteUsage (api vs web vs miss)
    source_rows = (await db.execute(
        select(RouteUsage.source, func.sum(RouteUsage.hit_count))
        .where(RouteUsage.hour >= thirty_ago)
        .where(func.lower(RouteUsage.route).in_(
            [f"/api/v1/services/{sl}" for sl in slugs]
            + [f"/services/{{slug}}" for sl in slugs]  # normalized form
            + [f"/services/{sl}" for sl in slugs]
        ))
        .group_by(RouteUsage.source)
    )).all()
    source_breakdown = {r[0]: int(r[1]) for r in source_rows}

    # Top routes for this domain's services
    route_patterns = [f"%{sl}%" for sl in slugs]
    top_routes = (await db.execute(
        select(RouteUsage.route, func.sum(RouteUsage.hit_count).label("total"))
        .where(RouteUsage.hour >= thirty_ago)
        .where(or_(*[RouteUsage.route.ilike(p) for p in route_patterns]))
        .group_by(RouteUsage.route)
        .order_by(func.sum(RouteUsage.hit_count).desc())
        .limit(20)
    )).all()

    # Daily unique IPs
    daily_ips = (await db.execute(
        select(
            func.date(UsageDetail.hour).label("day"),
            func.sum(UsageDetail.unique_ips).label("ips"),
        )
        .where(UsageDetail.dimension == "slug", UsageDetail.value.in_(slugs),
               UsageDetail.hour >= thirty_ago)
        .group_by(func.date(UsageDetail.hour))
        .order_by(func.date(UsageDetail.hour))
    )).all()

    # On-demand geo + agent analysis from nginx logs
    from app.audience import extract_audience_for_slugs, batch_geolocate, build_geo_summary

    audience = extract_audience_for_slugs(slugs, days=30)
    top_ips = [ip for ip, _ in audience["ip_hit_counts"].most_common(200)]
    geo_results = await batch_geolocate(top_ips)
    geo_summary = build_geo_summary(geo_results)

    return OwnerAudienceResponse(
        generated_at=now.isoformat(),
        domain=domain,
        services=[{"slug": s.slug, "name": s.name} for s in services],
        source_breakdown=source_breakdown,
        agent_breakdown=audience["agent_breakdown"],
        top_routes_30d=[{"route": r[0], "hits": int(r[1])} for r in top_routes],
        daily_unique_ips_30d=[{"date": str(r[0]), "ips": int(r[1])} for r in daily_ips],
        geo=geo_summary,
    )
