
import sys
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Windows-specific event loop policy for high-performance async operations
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.core.config import settings
from app.core.logging import setup_logging, get_logger
from app.db.pool import close_db_pool, get_db_pool, init_db_pool
from app.routes import database
from app.api.v1.router import api_v1_router

# Initialize application logging
setup_logging()
logger = get_logger("app.main")


# ============================================================
# APPLICATION LIFESPAN
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifecycle management.

    Initializes:
    1. PostgreSQL connection pool
    2. Existing MCP session manager (11 tools)
    3. Discord MCP session manager (4 tools)

    Both MCP applications have independent session managers.
    """

    logger.info(
        "Initializing %s (Environment: %s)...",
        settings.PROJECT_NAME,
        settings.ENVIRONMENT,
    )

    logger.info(
        "Database schema management is decoupled from server startup "
        "(no auto-migrations)."
    )

    # Initialize database connection pool
    try:
        await init_db_pool()
    except Exception as exc:
        logger.warning(
            "[Startup] Connection pool initialization note: %s",
            exc,
        )

    # Import MCP application factory
    from app.mcp.server import create_fresh_mcp_raw_app

    # Existing MCP application (11 tools)
    existing_mcp_raw_app = create_fresh_mcp_raw_app()

    # Start both independent MCP session managers
    async with AsyncExitStack() as stack:

        await stack.enter_async_context(
            existing_mcp_raw_app.router.lifespan_context(
                existing_mcp_raw_app
            )
        )

        await stack.enter_async_context(
            discord_mcp_raw_app.router.lifespan_context(
                discord_mcp_raw_app
            )
        )

        logger.info(
            "Existing MCP session manager started (11 tools)."
        )

        logger.info(
            "Discord MCP session manager started (4 tools)."
        )

        try:
            yield
        finally:
            logger.info(
                "Shutting down %s gracefully...",
                settings.PROJECT_NAME,
            )

    # Close database connection pool
    await close_db_pool()


# ============================================================
# FASTAPI APPLICATION
# ============================================================

is_production = settings.ENVIRONMENT.lower() == "production"

app = FastAPI(
    title=settings.PROJECT_NAME,
    description="RouteWise Backend API with Gemini AI and Supabase pgvector",
    version="1.0.0",
    docs_url=None if is_production else "/docs",
    redoc_url=None if is_production else "/redoc",
    openapi_url=None if is_production else "/openapi.json",
    lifespan=lifespan,
)


# ============================================================
# CORS MIDDLEWARE
# ============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


# ============================================================
# STANDARDIZED ERROR HANDLING
# ============================================================

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
):
    """
    Preserve FastAPI's detailed validation errors
    while preventing internal exposure.
    """

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "error": "Validation Error",
            "detail": exc.errors(),
        },
    )


@app.exception_handler(Exception)
async def generic_exception_handler(
    request: Request,
    exc: Exception,
):
    """
    Safe catch-all exception handler.
    """

    logger.error(
        "Unhandled exception on %s %s: %s",
        request.method,
        request.url.path,
        exc,
        exc_info=True,
    )

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": "Internal Server Error",
            "message": (
                "An unexpected error occurred. Please try again later."
            ),
        },
    )


# ============================================================
# REGISTER MODULAR ROUTES
# ============================================================

app.include_router(database.router)
app.include_router(api_v1_router)


# ============================================================
# EXISTING MCP SERVER — 11 TOOLS
# ============================================================

from app.mcp.server import (
    get_mcp_app,
    create_mcp_server,
    create_fresh_mcp_raw_app,
)

# Preserve the existing MCP endpoint and its default configuration.
app.mount(
    "/mcp",
    get_mcp_app(),
)


# ============================================================
# DISCORD MCP SERVER — 4 ROUTEWISE TOOLS ONLY
# ============================================================

# Create a separate MCP server without GitHub tools.
discord_mcp_server = create_mcp_server(
    include_github_tools=False
)

# Create an independent Streamable HTTP application.
discord_mcp_raw_app = create_fresh_mcp_raw_app(
    server=discord_mcp_server
)

# Apply the existing Bearer-token authentication.
discord_mcp_protected_app = get_mcp_app(
    raw_app=discord_mcp_raw_app
)

# Mount the separate Discord MCP endpoint.
app.mount(
    "/mcp-discord",
    discord_mcp_protected_app,
)


# ============================================================
# ROOT ENDPOINT
# ============================================================

@app.get(
    "/",
    tags=["General"],
    summary="Root landing endpoint",
    status_code=status.HTTP_200_OK,
)
async def root():
    """
    Landing endpoint providing project information.
    """

    return {
        "project": settings.PROJECT_NAME,
        "status": "online",
        "message": f"Welcome to {settings.PROJECT_NAME} API",
        "docs": "/docs",
    }


# ============================================================
# HEALTH CHECK
# ============================================================

@app.get(
    "/health",
    tags=["System"],
    summary="Health check endpoint",
    status_code=status.HTTP_200_OK,
)
async def health_check():
    """
    Health check for monitoring tools.
    """

    return {
        "status": "healthy",
        "environment": settings.ENVIRONMENT,
        "project": settings.PROJECT_NAME,
    }


@app.get(
    "/health/live",
    tags=["System"],
    summary="Liveness probe",
    status_code=status.HTTP_200_OK,
)
async def liveness_check():
    """
    Liveness probe returning 200 OK.
    """

    return {
        "status": "alive",
        "environment": settings.ENVIRONMENT,
        "project": settings.PROJECT_NAME,
    }


# ============================================================
# DATABASE READINESS CHECK
# ============================================================

@app.get(
    "/health/ready",
    tags=["System"],
    summary="Readiness probe",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "description": (
                "Application and database pool ready to accept traffic"
            )
        },
        503: {
            "description": (
                "Database connection pool is unavailable "
                "or database query failed"
            )
        },
    },
)
async def readiness_check():
    """
    Verify PostgreSQL connection pool availability.
    """

    pool = get_db_pool()

    if pool is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "database": "unavailable",
                "message": (
                    "Database connection pool is not initialized."
                ),
            },
        )

    try:
        async with pool.connection() as conn:
            await conn.execute("SELECT 1;")

        return {
            "status": "ready",
            "database": "connected",
            "environment": settings.ENVIRONMENT,
            "project": settings.PROJECT_NAME,
        }

    except Exception as exc:
        logger.warning(
            "[Readiness] Database connectivity check failed: %s",
            exc,
        )

        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "database": "disconnected",
                "message": (
                    "Database connectivity check failed."
                ),
            },
        )
