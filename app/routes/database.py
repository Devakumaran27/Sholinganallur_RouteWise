import logging
from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from app.db.pool import get_db_pool
from app.db.connections import get_connection

logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/api/database", tags=["Database"])


@router.get(
    "/health",
    summary="Check Supabase PostgreSQL and pgvector health status",
    status_code=status.HTTP_200_OK,
)
async def database_health():
    """
    Checks active database connectivity and pgvector readiness
    using the application connection pool without disclosing internal
    server versions or database identifiers.
    """
    try:
        pool = get_db_pool()
        if pool is not None:
            async with pool.connection() as conn:
                await conn.execute("SELECT 1;")
                ext_res = await (
                    await conn.execute(
                        "SELECT 1 FROM pg_extension WHERE extname = 'vector';"
                    )
                ).fetchone()
        else:
            conn = await get_connection()
            async with conn:
                await conn.execute("SELECT 1;")
                ext_res = await (
                    await conn.execute(
                        "SELECT 1 FROM pg_extension WHERE extname = 'vector';"
                    )
                ).fetchone()

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "healthy",
                "database": "connected",
                "pgvector": {
                    "installed": ext_res is not None,
                },
            },
        )

    except ValueError as ve:
        logger.warning("[Database Health] Configuration warning: %s", ve)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "database": "unconfigured",
                "message": "Database connection is not configured.",
                "pgvector": {"installed": False},
            },
        )
    except Exception as exc:
        logger.error("[Database Health] Connection check failed: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "database": "disconnected",
                "message": "Database connectivity check failed.",
                "pgvector": {"installed": False},
            },
        )
