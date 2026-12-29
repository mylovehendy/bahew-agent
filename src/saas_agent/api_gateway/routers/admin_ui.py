"""Optional SPA static hosting for the Refine Admin Dashboard at `/admin`."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

router = APIRouter(tags=["admin dashboard ui"])

_REPO_ROOT = Path(__file__).resolve().parents[4]
_ADMIN_DIST_DIR = _REPO_ROOT / "admin" / "dist"


def resolve_admin_dist_dir() -> Path:
    return _ADMIN_DIST_DIR


@router.get("/admin", include_in_schema=False)
async def redirect_admin_root() -> RedirectResponse:
    return RedirectResponse(url="/admin/", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.get("/admin/", response_class=HTMLResponse, include_in_schema=False)
@router.get("/admin/{subpath:path}", include_in_schema=False)
async def serve_admin_spa(subpath: str = ""):
    """Serve built Refine Admin SPA assets and client-side routes when `admin/dist` exists."""
    dist_dir = resolve_admin_dist_dir()
    index_file = dist_dir / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "Admin UI build not found. Run `npm install && npm run build` inside `admin/` "
                "or start Vite dev server via `npm run dev`."
            ),
        )

    if subpath:
        candidate = (dist_dir / subpath).resolve()
        try:
            candidate.relative_to(dist_dir.resolve())
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found") from exc
        if candidate.is_file():
            return FileResponse(candidate)

    return FileResponse(index_file)
