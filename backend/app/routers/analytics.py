"""Dashboard analytics and shareable PDF export endpoints."""

from __future__ import annotations

from datetime import date
from typing import Any
from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..security import SlidingWindowRateLimiter, TTLCache, get_client_ip
from ..services.analytics import build_dashboard_analytics
from ..services.pdf_export import generate_dashboard_pdf

router = APIRouter(prefix="/api/analytics", tags=["analytics"])

_pdf_cache = TTLCache(max_entries=4)
_pdf_limiter = SlidingWindowRateLimiter()


@router.get("/dashboard")
def get_dashboard(db: Session = Depends(get_db)) -> dict[str, Any]:
    return build_dashboard_analytics(db)


@router.get("/dashboard.pdf")
def export_dashboard_pdf(request: Request, db: Session = Depends(get_db)) -> Response:
    """Generate a shareable 2-page vector PDF snapshot of the Home Page dashboard (cached 60s)."""
    today_str = date.today().isoformat()
    filename = f"Nib_and_Ink_Dashboard_{today_str}.pdf"
    pdf_bytes = _pdf_cache.get(today_str)
    if pdf_bytes is None:
        _pdf_limiter.check_and_record(
            get_client_ip(request),
            max_events=10,
            window_seconds=60,
            detail="Too many PDF export requests. Please wait a moment.",
        )
        pdf_bytes = generate_dashboard_pdf(db)
        _pdf_cache.set(today_str, pdf_bytes, ttl_seconds=60)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
