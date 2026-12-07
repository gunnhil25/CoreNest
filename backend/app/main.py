from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect, select, text

from backend.app.config import settings
from backend.app.database import engine, Base, AsyncSessionLocal
from backend.app.models import BackupSettingsModel, CategoryModel, SessionModel, UserModel  # noqa: F401
from backend.app.api.auth import router as auth_router
from backend.app.api.users import router as users_router
from backend.app.api.sync import router as sync_router
from backend.app.api.pwa_sync import router as pwa_sync_router
from backend.app.api.backups import router as backups_router
from backend.app.api.members import router as members_router
from backend.app.api.categories import router as categories_router
from backend.app.api.expenses import router as expenses_router
from backend.app.schemas import HealthResponse

# Default categories to seed if database is new
DEFAULT_CATEGORIES = [
    {"name": "Rent", "icon": "building", "color": "#6d5dfc", "sort_order": 0},
    {"name": "Groceries", "icon": "basket", "color": "#27c6a5", "sort_order": 1},
    {"name": "Utilities", "icon": "bolt", "color": "#ef9b4e", "sort_order": 2},
    {"name": "Internet", "icon": "wifi", "color": "#4f8cff", "sort_order": 3},
    {"name": "Household Supplies", "icon": "home", "color": "#9f7aea", "sort_order": 4},
    {"name": "Other", "icon": "tag", "color": "#75809a", "sort_order": 5},
]


def ensure_schema_migrations(sync_conn) -> None:
    """Add new ownership columns on existing expenses tables without dropping data."""
    inspector = inspect(sync_conn)
    if not inspector.has_table("expenses"):
        return

    existing_cols = {col["name"] for col in inspector.get_columns("expenses")}
    dialect_name = sync_conn.dialect.name

    if "created_by_user_id" not in existing_cols:
        if dialect_name == "postgresql":
            sync_conn.execute(
                text(
                    "ALTER TABLE expenses ADD COLUMN created_by_user_id INTEGER "
                    "REFERENCES users(id) ON DELETE SET NULL"
                )
            )
        else:
            sync_conn.execute(
                text("ALTER TABLE expenses ADD COLUMN created_by_user_id INTEGER")
            )

    if "created_by_name" not in existing_cols:
        sync_conn.execute(
            text("ALTER TABLE expenses ADD COLUMN created_by_name VARCHAR(100)")
        )

    if "client_mutation_id" not in existing_cols:
        sync_conn.execute(
            text("ALTER TABLE expenses ADD COLUMN client_mutation_id VARCHAR(64)")
        )
        sync_conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_expenses_client_mutation_id "
                "ON expenses (client_mutation_id)"
            )
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Initialize DB tables and apply additive migrations
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(ensure_schema_migrations)

    # 2. Seed default categories if none exist
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(CategoryModel).limit(1))
        if result.scalar_one_or_none() is None:
            for cat_data in DEFAULT_CATEGORIES:
                session.add(CategoryModel(**cat_data))
            await session.commit()

    yield

    # Clean shutdown
    await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    description="Backend API and web server for CoreNest Household Finance Tracker",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API Routers
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(sync_router)
app.include_router(pwa_sync_router)
app.include_router(backups_router)
app.include_router(members_router)
app.include_router(categories_router)
app.include_router(expenses_router)


@app.get("/api/health", response_model=HealthResponse, tags=["Health"])
async def health_check():
    """Verify backend and database connectivity."""
    db_status = "connected"
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
    except Exception as e:
        db_status = f"error: {str(e)}"

    return HealthResponse(
        status="ok" if db_status == "connected" else "degraded",
        database=db_status,
        timestamp=datetime.now(timezone.utc).isoformat()
    )


# Locate frontend files (handles root or docker workdir)
BASE_DIR = Path(__file__).resolve().parent.parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"


@app.get("/", include_in_schema=False)
async def serve_index():
    index_file = FRONTEND_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"message": "Frontend index.html not found"}


@app.get("/manifest.json", include_in_schema=False)
async def serve_manifest():
    return FileResponse(
        FRONTEND_DIR / "manifest.json",
        media_type="application/manifest+json",
    )


@app.get("/sw.js", include_in_schema=False)
async def serve_sw():
    return FileResponse(
        FRONTEND_DIR / "sw.js",
        media_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/",
        },
    )


@app.get("/icon.svg", include_in_schema=False)
async def serve_icon_svg():
    return FileResponse(FRONTEND_DIR / "icon.svg", media_type="image/svg+xml")


@app.get("/icon-192.png", include_in_schema=False)
async def serve_icon_192():
    return FileResponse(FRONTEND_DIR / "icon-192.png", media_type="image/png")


@app.get("/icon-512.png", include_in_schema=False)
async def serve_icon_512():
    return FileResponse(FRONTEND_DIR / "icon-512.png", media_type="image/png")


@app.get("/apple-touch-icon.png", include_in_schema=False)
async def serve_apple_touch_icon():
    return FileResponse(FRONTEND_DIR / "apple-touch-icon.png", media_type="image/png")


# Mount static assets if any exist
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
