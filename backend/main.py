from uuid import UUID
from datetime import datetime
from typing import Annotated
from fastapi import FastAPI, HTTPException, Query, APIRouter, Depends
from fastapi.exceptions import RequestValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from psycopg2 import Error as DatabaseError
from ai_agent.agent import ask_ai
from ai_agent.http_client import AIServiceError
from core.settings import ROOT, WEB_HOST
from core.events import EventActor
from database.auth import Session
from database.alarms import acknowledge_alarm
from backend.reports import router as reports_router
from backend.auth import router as auth_router, require_user, require_manager, SecurityHeaders
from backend.realtime import router as realtime_router, realtime_lifespan
from backend.vision_observations import router as vision_observations_router
from backend.vision_preview import router as vision_preview_router
from backend.integration_status import router as integration_status_router
from backend.mailbox_test_status import router as mailbox_test_status_router
from backend.production_control import router as production_control_router
from backend.auto_control import router as auto_control_router
from backend.feeder_control import router as feeder_control_router
from database.events import list_events
from database.service import snapshot, list_runs, list_machine_runs, list_alarms

app = FastAPI(title='Blister AI System', version='2.0',docs_url=None,redoc_url=None,openapi_url=None,
              lifespan=realtime_lifespan)
app.add_middleware(TrustedHostMiddleware,allowed_hosts=[WEB_HOST])
app.add_middleware(SecurityHeaders)
monitoring = APIRouter(dependencies=[Depends(require_user)])

@app.exception_handler(RequestValidationError)
async def validation_error_handler(request, exc):
    # Pydantic errors may contain input values, including passwords. Never echo them.
    return JSONResponse(status_code=422,content={'error':{'code':'INVALID_REQUEST','message':'Invalid request data'}})

@app.exception_handler(DatabaseError)
async def db_error_handler(request, exc):
    return JSONResponse(status_code=503, content={'error':{'code':'DATABASE_UNAVAILABLE','message':'Database chưa sẵn sàng. Kiểm tra kết nối và chạy migration.'}})

@app.exception_handler(AIServiceError)
async def ai_service_error_handler(request, exc):
    return JSONResponse(status_code=exc.status_code, content={'error':{'code':exc.code,'message':str(exc)}})

@app.exception_handler(LookupError)
async def lookup_error_handler(request, exc):
    return JSONResponse(status_code=404,content={'error':{'code':'NOT_FOUND','message':'Không tìm thấy phiên chạy.'}})

@app.get('/')
def home():
    return RedirectResponse('/dashboard/')

@app.get('/health')
def health():
    from database.connection import transaction
    with transaction(readonly=True) as cur:
        cur.execute('SELECT name FROM blister.migrations ORDER BY name')
        versions = [r[0] for r in cur.fetchall()]
    return {'status':'ready','schema_versions':versions}

@monitoring.get('/events')
def events(limit: Annotated[int, Query(ge=1,le=200)]=50,
           cursor: Annotated[str | None, Query(max_length=1024)]=None,
           start: datetime | None=None, end: datetime | None=None,
           category: str | None=None, event_type: str | None=None, source: str | None=None,
           collection_run_id: UUID | None=None, machine_run_id: UUID | None=None,
           session: Annotated[Session,Depends(require_user)]=None):
    try:
        return list_events(include_auth=session is None or session.role=='MANAGER',
                           limit=limit,cursor=cursor,start=start,end=end,category=category,
                           event_type=event_type,source=source,collection_run_id=collection_run_id,
                           machine_run_id=machine_run_id)
    except ValueError as exc:
        raise HTTPException(status_code=422,detail='Invalid event filters, time range, limit or cursor') from exc

@monitoring.get('/runs')
def runs():
    return list_runs()

@monitoring.get('/machine-runs')
def machine_runs(collection_run_id: UUID | None=None, start: datetime | None=None, end: datetime | None=None):
    try:
        return list_machine_runs(collection_run_id, start=start, end=end)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail='Invalid machine run time range') from exc

@monitoring.get('/snapshot')
def get_snapshot(run_id: UUID | None=None, machine_run_id: UUID | None=None, limit: Annotated[int | None, Query(ge=1, le=1000)]=None):
    effective_limit = limit if limit is not None else (500 if machine_run_id is not None else 10)
    return snapshot(run_id, machine_run_id=machine_run_id, _product_limit=effective_limit)

@monitoring.get('/machine-status')
def machine_status(run_id: UUID | None=None):
    return snapshot(run_id)['current_machine']

@monitoring.get('/analytics/all')
def analytics_all(run_id: UUID | None=None, machine_run_id: UUID | None=None):
    s=snapshot(run_id, machine_run_id=machine_run_id)
    return {key:s[key] for key in ('machine_status','vision_status','run','as_of','product_scope')}

@monitoring.get('/production-summary')
@monitoring.get('/vision-summary')
def production_summary(run_id: UUID | None=None, machine_run_id: UUID | None=None):
    v=snapshot(run_id, machine_run_id=machine_run_id)['vision_status']
    return {'total_product':v['total_checked'],**v}

@monitoring.get('/vision-result')
def vision_result(run_id: UUID | None=None, machine_run_id: UUID | None=None):
    return snapshot(run_id, machine_run_id=machine_run_id)['products']

@monitoring.get('/machine-data')
def machine_data(run_id: UUID | None=None):
    sample=snapshot(run_id)['current_machine']['sample']
    return [sample] if sample else []

@monitoring.get('/alarms/active')
def active_alarms(run_id: UUID | None=None):
    return list_alarms(run_id, active_only=True)

@monitoring.get('/alarms/history')
def alarm_instances_history(run_id: UUID | None=None):
    return list_alarms(run_id, active_only=False)

@monitoring.get('/alarm-history')
def alarm_history(run_id: UUID | None=None):
    return snapshot(run_id)['alarm_history']

@monitoring.get('/latest-alarm')
def latest_alarm(run_id: UUID | None=None):
    history=snapshot(run_id)['alarm_history']
    return history[0] if history else {'status':'NO_ALARM'}

@monitoring.post('/alarms/{alarm_instance_id}/ack')
def ack_alarm(alarm_instance_id: UUID,session: Annotated[Session,Depends(require_manager)]):
    return acknowledge_alarm(alarm_instance_id,session.user_id,
                             audit_actor=EventActor(id=session.user_id,name=session.username))

class AIRequest(BaseModel):
    question: str = Field(min_length=1,max_length=2000)
    run_id: UUID | None=None
    @field_validator('question')
    @classmethod
    def nonblank(cls,value):
        if not value.strip(): raise ValueError('Question must not be blank')
        return value.strip()

@monitoring.post('/ai-chat')
def ai_chat(request: AIRequest):
    s=snapshot(request.run_id)
    answer=ask_ai(request.question, context=s)
    # Recheck freshness after slow model inference, never return an old green badge.
    latest=snapshot(request.run_id)
    return {'answer':answer,'assessment_level':latest['assessment_level'],'as_of':s['as_of'],
            'notice':'Phân tích theo snapshot lúc gửi; không phải lệnh điều khiển máy.'}

@monitoring.get('/ai-diagnosis')
def ai_diagnosis(run_id: UUID | None=None):
    return ai_chat(AIRequest(question='Đánh giá dữ liệu và cảnh báo của phiên này.',run_id=run_id))

app.include_router(auth_router)
app.include_router(monitoring)
app.include_router(realtime_router)
app.include_router(vision_observations_router)
app.include_router(vision_preview_router)
app.include_router(integration_status_router)
app.include_router(mailbox_test_status_router)
app.include_router(production_control_router)
app.include_router(auto_control_router)
app.include_router(feeder_control_router)
app.include_router(reports_router)

app.mount('/dashboard', StaticFiles(directory=ROOT/'dashboard', html=True), name='dashboard')
