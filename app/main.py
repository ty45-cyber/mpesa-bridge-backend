# main.py
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from config import get_settings
from database import check_db_health, init_db
from routers import auth, bridge, dashboard, transactions, webhooks

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")
    await init_db()
    db_healthy = await check_db_health()
    if not db_healthy:
        logger.critical("Database health check failed on startup — aborting")
        raise RuntimeError("Database unavailable")
    logger.info("Database connection verified")
    logger.info(f"{settings.app_name} is ready to accept connections")
    yield
    logger.info(f"{settings.app_name} shutting down gracefully")


app = FastAPI(
    title="MpesaBridge",
    description=(
        "Payment reliability infrastructure that guarantees M-Pesa STK Push "
        "transaction completion regardless of network or API conditions."
    ),
    version=settings.app_version,
    docs_url="/docs" if settings.debug else None,
    redoc_url="/redoc" if settings.debug else None,
    lifespan=lifespan,
)


# --- CORS ---

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:3000",
        "https://mpesabridge.io",
        "https://www.mpesabridge.io",
        "https://app.mpesabridge.io",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- Request Timing Middleware ---

@app.middleware("http")
async def request_timing_middleware(request: Request, call_next):
    start = time.monotonic()
    response = await call_next(request)
    duration_ms = int((time.monotonic() - start) * 1000)
    response.headers["X-Response-Time-Ms"] = str(duration_ms)
    logger.info(
        f"{request.method} {request.url.path} "
        f"status={response.status_code} duration={duration_ms}ms"
    )
    return response


# --- Exception Handlers ---

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = []
    for error in exc.errors():
        field = " -> ".join(str(loc) for loc in error["loc"])
        errors.append({"field": field, "message": error["msg"]})

    logger.warning(
        f"Validation error on {request.method} {request.url.path}: {errors}"
    )

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": "Validation failed", "errors": errors},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception(
        f"Unhandled exception on {request.method} {request.url.path}: {exc}"
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "An unexpected error occurred. Our team has been notified."},
    )


# --- Routers ---

app.include_router(auth.router)
app.include_router(bridge.router)
app.include_router(transactions.router)
app.include_router(dashboard.router)
app.include_router(webhooks.router)


# --- Health & Meta ---

@app.get("/health", tags=["System"])
async def health_check() -> dict:
    db_healthy = await check_db_health()
    return {
        "status": "healthy" if db_healthy else "degraded",
        "version": settings.app_version,
        "database": "connected" if db_healthy else "unreachable",
        "environment": settings.daraja_environment,
    }


@app.get("/", tags=["System"])
async def root() -> dict:
    return {
        "name": settings.app_name,
        "version": settings.app_version,
        "description": "M-Pesa payment reliability infrastructure for B2B SaaS",
        "docs": "/docs" if settings.debug else "Contact support@mpesabridge.io",
        "status": "operational",
    }