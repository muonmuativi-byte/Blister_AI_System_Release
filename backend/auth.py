"""Browser session boundary: backend authorization and CSRF, independent of UI visibility."""
from collections import OrderedDict, deque
from threading import Lock
from time import monotonic
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from core.auth import LoginInput, csrf_for
from core.settings import WEB_ORIGIN, COOKIE_SECURE, SESSION_HOURS
from database.auth import Session, InvalidSession, InvalidCredentials, get_session, login, logout
import secrets

COOKIE_NAME = '__Host-scada_session' if COOKIE_SECURE else 'scada_session'
router = APIRouter()


class LoginLimiter:
    """Bounded per-process/IP guard. Multi-worker distributed throttling is a later deployment concern."""
    def __init__(self):
        self.entries=OrderedDict()
        self.lock=Lock()

    def check(self,key):
        now=monotonic()
        with self.lock:
            bucket=self.entries.pop(key,deque())
            while bucket and bucket[0]<=now-60: bucket.popleft()
            self.entries[key]=bucket
            while len(self.entries)>4096: self.entries.popitem(last=False)
            if len(bucket)>=10:
                raise HTTPException(429,'Too many login attempts; retry later',headers={'Retry-After':'60'})
            bucket.append(now)


LOGIN_LIMITER=LoginLimiter()


def check_origin(request):
    if request.headers.get('origin') != WEB_ORIGIN:
        raise HTTPException(403,'Request origin rejected')


def require_user(request: Request):
    token=request.cookies.get(COOKIE_NAME)
    try:
        session=get_session(token)
    except InvalidSession:
        raise HTTPException(401,'Login required') from None
    if request.method not in ('GET','HEAD','OPTIONS'):
        check_origin(request)
        supplied=request.headers.get('x-csrf-token','')
        if not supplied.isascii() or not secrets.compare_digest(supplied,csrf_for(token)):
            raise HTTPException(403,'CSRF validation failed')
    return session


def require_manager(session: Annotated[Session,Depends(require_user)]):
    if session.role!='MANAGER':
        raise HTTPException(403,'Manager role required')
    return session


def session_response(session,token):
    return {'user':session.public_user(),'expires_at':session.expires_at,'csrf_token':csrf_for(token)}


@router.post('/auth/login')
def auth_login(data: LoginInput,request: Request,response: Response):
    check_origin(request)
    if request.headers.get('x-scada-request')!='1':
        raise HTTPException(403,'Same-origin login request required')
    LOGIN_LIMITER.check(request.client.host if request.client else 'unknown')
    try:
        session,token=login(data.username,data.password.get_secret_value(),session_hours=SESSION_HOURS,
                            previous_token=request.cookies.get(COOKIE_NAME))
    except InvalidCredentials:
        raise HTTPException(401,'Invalid username or password') from None
    response.set_cookie(COOKIE_NAME,token,max_age=SESSION_HOURS*3600,httponly=True,
                        secure=COOKIE_SECURE,samesite='strict',path='/')
    return session_response(session,token)


@router.get('/auth/me')
def auth_me(request: Request,session: Annotated[Session,Depends(require_user)]):
    return session_response(session,request.cookies[COOKIE_NAME])


@router.post('/auth/logout')
def auth_logout(response: Response,session: Annotated[Session,Depends(require_user)]):
    logout(session)
    response.delete_cookie(COOKIE_NAME,path='/',secure=COOKIE_SECURE,httponly=True,samesite='strict')
    return {'status':'LOGGED_OUT'}


class SecurityHeaders:
    def __init__(self,app): self.app=app

    async def __call__(self,scope,receive,send):
        async def secured(message):
            if message['type']=='http.response.start':
                message={**message,'headers':[(k,v) for k,v in message.get('headers',[]) if k.lower()!=b'cache-control']+
                         [(b'cache-control',b'no-store'),(b'x-content-type-options',b'nosniff'),
                          (b'referrer-policy',b'same-origin')]}
            await send(message)
        await self.app(scope,receive,secured)
