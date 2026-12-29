"""Public SaaS landing page and static asset routes served at `/`, `/index.html`, and `/landing-assets/*`."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse

router = APIRouter(tags=["landing"])

_LANDING_DIR = Path(__file__).resolve().parents[2] / "static" / "landing"


def resolve_landing_dir() -> Path:
    return _LANDING_DIR


@router.get("/", include_in_schema=False)
@router.get("/index.html", include_in_schema=False)
async def landing_page() -> FileResponse:
    """Serve the Bahew Agent SaaS product homepage."""
    index_file = resolve_landing_dir() / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Landing page assets not found.",
        )
    return FileResponse(
        index_file,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/landing-assets/{asset_path:path}", include_in_schema=False)
async def serve_landing_asset(asset_path: str) -> FileResponse:
    """Serve static assets for the public landing page with path-traversal protection."""
    landing_dir = resolve_landing_dir().resolve()
    if not asset_path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    candidate = (landing_dir / asset_path).resolve()
    try:
        candidate.relative_to(landing_dir)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    media_type = "image/webp" if candidate.suffix.lower() == ".webp" else None
    return FileResponse(
        candidate,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=300"},
    )
