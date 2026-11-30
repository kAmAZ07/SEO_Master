from contextlib import asynccontextmanager
import uuid

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import uvicorn

from services.event_relay import start_relay, stop_relay, sync_db_runner
from services.management_service.config import settings
from services.management_service.db.session import SessionLocal, get_db_health, init_db
from services.management_service.events.consumers import consumers_are_running, start_consumers, stop_consumers
from services.management_service.events.publishers import check_rabbitmq_connection
from services.management_service.api.endpoints import executions, hitl, internal, projects, tasks
from config.logging_config import setup_logging, get_logger


setup_logging("management-service")
logger = get_logger(__name__, service_name="management-service")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Management Service")

    try:
        init_db()
    except Exception:
        logger.error("Failed to initialize management database")
        raise RuntimeError("MANAGEMENT_DATABASE_NOT_READY") from None

    try:
        await start_consumers()
    except Exception as exc:
        logger.error("Failed to start mandatory Management Service consumers (%s)", type(exc).__name__)
        raise RuntimeError("MANAGEMENT_CONSUMER_STARTUP_FAILED") from None

    relay_task, relay_stop = start_relay(sync_db_runner(SessionLocal), settings.rabbitmq_url)
    try:
        logger.info("Management Service started successfully")
        yield
    finally:
        logger.info("Shutting down Management Service")

        await stop_relay(relay_task, relay_stop)
        await stop_consumers()

        logger.info("Management Service stopped")


app = FastAPI(
    title="Management Service",
    description="Orchestration, projects, tasks, HITL workflow, saga coordination",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.ENVIRONMENT != "production" else None,
    redoc_url="/redoc" if settings.ENVIRONMENT != "production" else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    correlation_id = request.headers.get("X-Correlation-ID", str(uuid.uuid4()))
    request.state.correlation_id = correlation_id

    try:
        response = await call_next(request)
    except Exception as exc:
        # Return before the ASGI server logs the original exception and its SQL or driver details.
        logger.error("Unhandled request failure (%s), request %s", type(exc).__name__, correlation_id)
        response = JSONResponse(status_code=500, content={
            "detail": "Internal server error",
            "correlation_id": correlation_id,
        })
    response.headers["X-Correlation-ID"] = correlation_id

    return response


@app.middleware("http")
async def logging_middleware(request: Request, call_next):
    logger.info(
        "Request started",
        extra={
            "method": request.method,
            "path": request.url.path,
            "correlation_id": getattr(request.state, "correlation_id", None),
        },
    )

    response = await call_next(request)

    logger.info(
        "Request completed",
        extra={
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "correlation_id": getattr(request.state, "correlation_id", None),
        },
    )

    return response


@app.get("/health", status_code=status.HTTP_200_OK)
async def health_check():
    return {
        "status": "healthy",
        "service": "management-service",
        "version": "1.0.0",
    }


@app.get("/health/ready", status_code=status.HTTP_200_OK)
async def readiness_check():
    db_healthy = get_db_health()["status"] == "healthy"
    rabbitmq_healthy = False
    consumers_healthy = consumers_are_running()

    try:
        rabbitmq_healthy = await check_rabbitmq_connection()
    except Exception as exc:
        logger.error("RabbitMQ health check failed (%s)", type(exc).__name__)

    if not db_healthy or not rabbitmq_healthy or not consumers_healthy:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unhealthy",
                "database": "up" if db_healthy else "down",
                "rabbitmq": "up" if rabbitmq_healthy else "down",
                "consumers": "up" if consumers_healthy else "down",
            },
        )

    return {
        "status": "ready",
        "database": "up",
        "rabbitmq": "up",
        "consumers": "up",
    }


def _include_routers(fastapi_app: FastAPI) -> None:
    fastapi_app.include_router(executions.router, prefix="/internal/executions", tags=["executions"])
    fastapi_app.include_router(projects.router, prefix="/api/v1/projects", tags=["projects"])
    fastapi_app.include_router(tasks.router, prefix="/api/v1/tasks", tags=["tasks"])
    fastapi_app.include_router(hitl.router, prefix="/api/v1/hitl", tags=["hitl"])
    fastapi_app.include_router(internal.router, prefix="/internal", tags=["internal"])


_include_routers(app)


if __name__ == "__main__":
    uvicorn.run(
        "services.management_service.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.ENVIRONMENT == "development",
        log_level=settings.LOG_LEVEL.lower(),
    )
