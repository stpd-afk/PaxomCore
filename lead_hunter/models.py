from __future__ import annotations

from datetime import datetime
import math
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator
from shapely.geometry import Point, shape


class SearchArea(BaseModel):
    type: Literal["Polygon"] = "Polygon"
    coordinates: list[list[tuple[float, float]]]

    @model_validator(mode="after")
    def validate_polygon(self):
        if len(self.coordinates) != 1 or not 4 <= len(self.coordinates[0]) <= 300:
            raise ValueError("Выделите одну область: от 3 до 299 вершин")
        ring = self.coordinates[0]
        if ring[0] != ring[-1]:
            raise ValueError("Контур области должен быть замкнут")
        if any(not math.isfinite(x) or not math.isfinite(y) or not -180 <= x <= 180 or not -85 <= y <= 85 for x, y in ring):
            raise ValueError("Недопустимые координаты области")
        polygon = shape(self.model_dump())
        if not polygon.is_valid or polygon.is_empty or polygon.area <= 0:
            raise ValueError("Контур области пересекается или имеет нулевую площадь")
        return self

    def contains(self, coordinates: tuple[float, float] | None) -> bool:
        return bool(coordinates is not None and shape(self.model_dump()).covers(Point(*coordinates)))

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        return shape(self.model_dump()).bounds


class SearchParams(BaseModel):
    niche: str = Field(min_length=2)
    city: str = ""
    search_area: SearchArea | None = None

    @model_validator(mode="after")
    def validate_location(self):
        self.city = self.city.strip()
        if self.search_area is None and len(self.city) < 2:
            raise ValueError("Укажите населённый пункт или выделите область на карте")
        return self


class Lead(BaseModel):
    company_name: str = "Unknown"
    website: HttpUrl | None = None
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    city: str
    requested_city: str | None = None
    detected_city: str | None = None
    location_match: bool | None = None
    category: str | None = None
    coordinates: str | None = None
    rating: float | None = None
    reviews_count: int | None = None
    branch_count: int | None = None
    schedule: str | None = None
    lead_source: str | None = None
    merged_from: str | None = None
    source: str
    source_url: str | None = None
    description: str | None = None
    score: int = 0
    lead_type: str = "unknown"
    reasons: str | None = None
    is_good_fit: bool = False
    is_relevant: bool = False
    size_guess: str = "unknown"
    website_complexity_guess: str = "unknown"
    website_status: str | None = None
    website_confidence: float | None = None
    website_score: int | None = None
    is_one_page: bool | None = None
    page_count: int | None = None
    https_enabled: bool | None = None
    mobile_friendly: bool | None = None
    responsive: bool | None = None
    load_time: float | None = None
    js_errors: int | None = None
    broken_links: int | None = None
    website_problems: str | None = None
    lead_score: int | None = None
    lead_priority: str | None = None
    lead_reasons: str | None = None
    website_analyzed_at: datetime | None = None
    outreach_score: int = 0
    outreach_channel: str | None = None
    outreach_angle: str | None = None
    next_action: str | None = None
    outreach_message: str | None = None
    outreach_status: str = "new"
    outreach_prepared_at: datetime | None = None
    social_links: str | None = None
    external_profiles: str | None = None
    enrichment_sources: str | None = None
    enrichment_status: str = "new"
    enrichment_confidence: int = 0
    search_queries_used: str | None = None
    rejected_candidates: str | None = None
    found_candidates: str | None = None
    business_size_score: int = 0
    freshness_score: int = 0
    freshness_status: str = "unknown"
    owner_access_score: int = 0
    automation_fit_score: int = 0
    final_score: int = 0
    business_opportunity_score: int = 0
    legal_status: str = "unknown"
    legal_status_source: str | None = None
    legal_status_checked_at: datetime | None = None
    legal_status_reason: str | None = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
