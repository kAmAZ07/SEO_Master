import hmac
import uuid
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from config.logging_config import get_logger, setup_logging
from services.client_api_gateway.auth.access_control import require_patch_ip_whitelisted
from services.client_api_gateway.config import is_development, settings
from services.client_api_gateway.db import get_db, init_db
from services.client_api_gateway.db.models import DeploymentLog
from services.client_api_gateway.hitl_executor import HITLExecutor, wordpress_target
from services.client_api_gateway import recovery
from services.client_api_gateway import tilda_worker
from shared.hitl_execution import BlockInspection, ExecutionError, ExecutionRequest
from shared.hitl_rollback import RollbackRequest
from services.client_api_gateway.routes import (
    health_router,
    key_management_router,
    patch_router,
    tilda_webhook_router,
)

logger = get_logger(__name__)


class InternalDeployRequest(BaseModel):
    project_id: str = Field(..., min_length=1)
    task_id: Optional[str] = None
    change_type: str = Field(..., min_length=1)
    entity_id: str = Field(..., min_length=1)
    entity_type: str = Field(..., min_length=1)
    changes: Any
    metadata: Dict[str, Any] = Field(default_factory=dict)
    correlation_id: Optional[str] = None
    status: Optional[str] = 'received'


class InternalDeployResponse(BaseModel):
    change_id: str
    deployment_id: str
    status: str
    warnings: List[Dict[str, Any]] = Field(default_factory=list)


class InternalRollbackResponse(BaseModel):
    deployment_id: str
    rollback_status: str
    status: str
    warnings: List[Dict[str, Any]] = Field(default_factory=list)


def _require_internal_api_key(
    x_internal_api_key: str = Header(..., alias='X-Internal-API-Key'),
):
    if not settings.INTERNAL_API_KEY or len(settings.INTERNAL_API_KEY) < 32:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='INTERNAL_API_KEY not configured',
        )

    if not hmac.compare_digest(x_internal_api_key, settings.INTERNAL_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Invalid internal API key',
        )


def _require_execution_caller(x_client_execution_key: str | None = Header(default=None)) -> None:
    key = settings.CLIENT_EXECUTION_API_KEY.encode()
    if len(key) < 32 or any(hmac.compare_digest(key, (other or '').encode()) for other in (
        settings.INTERNAL_API_KEY, settings.MANAGEMENT_EXECUTOR_API_KEY, settings.TILDA_INTERNAL_API_KEY,
    )):
        raise HTTPException(503, 'client_execution_identity_unconfigured')
    if x_client_execution_key is None or not hmac.compare_digest(x_client_execution_key.encode(), key):
        raise HTTPException(401, 'client_execution_identity_required')


def _normalize_cors_list(origins: str) -> List[str]:
    if not origins:
        return ['*']
    return [origin.strip() for origin in origins.split(',') if origin.strip()]


app = FastAPI(
    title='Client API Gateway',
    description='Secure gateway for deploying client changes',
    version='1.0.0',
    docs_url='/docs' if is_development() else None,
    redoc_url='/redoc' if is_development() else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_normalize_cors_list(settings.CORS_ORIGINS),
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=[method.strip() for method in settings.CORS_ALLOW_METHODS.split(',')],
    allow_headers=[header.strip() for header in settings.CORS_ALLOW_HEADERS.split(',')],
)

app.include_router(health_router)
app.include_router(patch_router)
app.include_router(key_management_router)
app.include_router(tilda_webhook_router)


@app.post('/internal/wordpress/block-preview')
async def inspect_block(payload: BlockInspection, _auth: None = Depends(_require_internal_api_key)) -> dict[str, Any]:
    try:
        target = wordpress_target(payload.project_id)
        return await target.inspect_block(payload)
    except ExecutionError as exc:
        raise HTTPException(409, "wordpress_block_manual_required") from exc


@app.post('/internal/executions')
async def execute_approved_operation(payload: ExecutionRequest, request: Request,
                                     _auth: None = Depends(_require_execution_caller)):
    try:
        return await HITLExecutor(request.headers.get('authorization', '')).execute(payload)
    except ExecutionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get('/internal/executions/{operation_id}')
async def read_approved_operation(operation_id: uuid.UUID, request: Request,
                                  _auth: None = Depends(_require_execution_caller)):
    return await HITLExecutor(request.headers.get('authorization', '')).read(str(operation_id))


@app.post('/internal/executions/{operation_id}/cancel')
async def cancel_prepared_operation(operation_id: uuid.UUID, request: Request,
                                    _auth: None = Depends(_require_execution_caller)) -> dict[str, Any]:
    return await HITLExecutor(request.headers.get('authorization', '')).cancel(str(operation_id))


@app.post('/internal/executions/{operation_id}/rollback')
async def rollback_operation(operation_id: uuid.UUID, payload: RollbackRequest, request: Request,
                             _auth: None = Depends(_require_execution_caller)) -> dict[str, Any]:
    try:
        return await HITLExecutor(request.headers.get('authorization', '')).rollback(str(operation_id), payload)
    except ExecutionError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.on_event('startup')
async def startup_event():
    setup_logging(settings.SERVICE_NAME)

    try:
        init_db()
    except Exception:
        logger.error('Failed to initialize client gateway database')
        raise RuntimeError('CLIENT_DATABASE_NOT_READY') from None
    app.state.execution_recovery_task = recovery.start()
    app.state.tilda_read_task = tilda_worker.start()
    logger.info(
        f'Starting {settings.SERVICE_NAME}',
        extra={
            'environment': settings.ENVIRONMENT,
            'port': settings.SERVICE_PORT,
        },
    )


@app.on_event('shutdown')
async def shutdown_event():
    await recovery.stop(getattr(app.state, 'execution_recovery_task', None))
    await recovery.stop(getattr(app.state, 'tilda_read_task', None))
    logger.info(f'Shutting down {settings.SERVICE_NAME}')


@app.middleware('http')
async def client_patch_ip_whitelist_middleware(request: Request, call_next):
    if request.method.upper() == 'PATCH' and request.url.path.startswith('/api/client/'):
        try:
            require_patch_ip_whitelisted(request)
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={'detail': exc.detail},
            )

    return await call_next(request)


@app.middleware('http')
async def correlation_id_middleware(request: Request, call_next):
    correlation_id = request.headers.get('X-Correlation-ID', str(uuid.uuid4()))
    request.state.correlation_id = correlation_id

    try:
        response = await call_next(request)
    except Exception as exc:
        # Return before the ASGI server logs the original exception and its SQL or driver details.
        logger.error('Unhandled request failure (%s)', type(exc).__name__,
                     extra={'correlation_id': correlation_id})
        response = JSONResponse(status_code=500, content={
            'detail': 'Internal server error',
            'correlation_id': correlation_id,
        })
    response.headers['X-Correlation-ID'] = correlation_id

    return response


@app.get('/')
async def root():
    return {
        'service': settings.SERVICE_NAME,
        'version': '1.0.0',
        'status': 'running',
        'environment': settings.ENVIRONMENT,
    }


@app.post('/internal/deploy', response_model=InternalDeployResponse)
async def internal_deploy(
    payload: InternalDeployRequest,
    request: Request,
    db: Session = Depends(get_db),
    _auth: None = Depends(_require_internal_api_key),
):
    raise HTTPException(409, "version_bound_execution_required")


@app.get('/changes/pending/{project_id}')
async def get_pending_changes(
    project_id: str,
    limit: int = 50,
    status_filter: Optional[str] = None,
    db: Session = Depends(get_db),
    _auth: None = Depends(_require_internal_api_key),
):
    query = db.query(DeploymentLog).filter(DeploymentLog.project_id == project_id)

    if status_filter:
        query = query.filter(DeploymentLog.status == status_filter)
    else:
        query = query.filter(DeploymentLog.status.in_(['received', 'pending']))

    logs = query.order_by(DeploymentLog.created_at.desc()).limit(limit).all()

    results = []
    for log in logs:
        dispatch_meta = (log.meta or {}).get('dispatch', {}) if isinstance(log.meta, dict) else {}
        results.append(
            {
                'change_id': str(log.id),
                'project_id': log.project_id,
                'task_id': log.task_id,
                'change_type': log.change_type,
                'entity_id': log.entity_id,
                'entity_type': log.entity_type,
                'status': log.status,
                'error_message': log.error_message,
                'created_at': log.created_at.isoformat() if log.created_at else None,
                'applied_at': log.applied_at.isoformat() if log.applied_at else None,
                'correlation_id': log.correlation_id,
                'warnings': dispatch_meta.get('warnings') or [],
            }
        )

    return results


@app.post('/internal/deploy/{deployment_id}/rollback', response_model=InternalRollbackResponse)
async def rollback_internal_deploy(
    deployment_id: str,
    request: Request,
    db: Session = Depends(get_db),
    _auth: None = Depends(_require_internal_api_key),
):
    raise HTTPException(409, "version_bound_rollback_required")


if __name__ == '__main__':
    import uvicorn

    uvicorn.run(
        'services.client_api_gateway.main:app',
        host='0.0.0.0',
        port=settings.SERVICE_PORT,
        reload=is_development(),
        log_level=settings.LOG_LEVEL.lower(),
    )

