"""Server-side sessions and Auth audit. No automatic account creation at startup."""
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4
from core.auth import LoginInput, NewUser, HASHER, hash_password, verify_password, token_digest
from core.events import EventActor
from database.connection import transaction
from database.events import emit_transition


class InvalidSession(PermissionError):
    pass


class InvalidCredentials(PermissionError):
    pass


@dataclass(frozen=True)
class Session:
    id: str
    user_id: str
    username: str
    role: str
    expires_at: datetime

    def public_user(self):
        return {'id':self.user_id,'username':self.username,'role':self.role}


def create_user(**values):
    user = NewUser(**values)
    encoded = hash_password(user.password.get_secret_value())
    uid = str(uuid4())
    with transaction() as cur:
        cur.execute('INSERT INTO blister.users(id,username,password_hash,role) VALUES(%s,%s,%s,%s)',
                    (uid,user.username,encoded,user.role))
    return {'id':uid,'username':user.username,'role':user.role}


def login(username,password,*,session_hours=8,previous_token=None):
    data = LoginInput(username=username,password=password)
    if type(session_hours) is not int or not 1 <= session_hours <= 24:
        raise ValueError('Invalid session duration')
    session = token = None
    with transaction() as cur:
        cur.execute('SELECT id,username,password_hash,role,is_active FROM blister.users WHERE username=%s FOR UPDATE',
                    (data.username,))
        user = cur.fetchone()
        valid = verify_password(user[2] if user else None,data.password.get_secret_value())
        if not user or not valid or not user[4]:
            # No submitted username/password/token is copied to immutable history.
            emit_transition(cur,'LOGIN_FAILED',uuid4(),source='SYSTEM',message='Login rejected',
                            metadata={'reason':'INVALID_CREDENTIALS'})
        else:
            if HASHER.check_needs_rehash(user[2]):
                cur.execute('UPDATE blister.users SET password_hash=%s WHERE id=%s',
                            (hash_password(data.password.get_secret_value()),str(user[0])))
            cur.execute('SELECT clock_timestamp()')
            now = cur.fetchone()[0]
            token = secrets.token_urlsafe(32)
            sid,uid = str(uuid4()),str(user[0])
            expires = now+timedelta(hours=session_hours)
            # Successful re-login rotates the browser session; invalid login does not change it.
            if valid_token(previous_token):
                cur.execute('UPDATE blister.auth_sessions SET revoked_at=clock_timestamp() WHERE token_hash=%s AND revoked_at IS NULL',
                            (token_digest(previous_token),))
            cur.execute('INSERT INTO blister.auth_sessions(id,token_hash,user_id,expires_at) VALUES(%s,%s,%s,%s)',
                        (sid,token_digest(token),uid,expires))
            cur.execute('UPDATE blister.users SET last_login_at=%s WHERE id=%s',(now,uid))
            emit_transition(cur,'LOGIN_SUCCESS',sid,timestamp=now,source='SYSTEM',message='Login succeeded',
                            actor=EventActor(id=uid,name=user[1]))
            session = Session(sid,uid,user[1],user[3],expires)
    if session is None:
        raise InvalidCredentials('Invalid credentials')  # Audit commits before rejection.
    return session,token


def valid_token(token):
    return isinstance(token,str) and re.fullmatch(r'[A-Za-z0-9_-]{43}',token) is not None


def get_session(token):
    if not valid_token(token):
        raise InvalidSession('Session required')
    with transaction(readonly=True) as cur:
        cur.execute("""SELECT s.id,u.id,u.username,u.role,s.expires_at FROM blister.auth_sessions s
            JOIN blister.users u ON u.id=s.user_id
            WHERE s.token_hash=%s AND s.revoked_at IS NULL AND s.expires_at>clock_timestamp() AND u.is_active=true""",
            (token_digest(token),))
        row = cur.fetchone()
    if row is None or row[3] not in ('OBSERVER','MANAGER'):
        raise InvalidSession('Session invalid or expired')
    return Session(str(row[0]),str(row[1]),row[2],row[3],row[4])


def logout(session):
    with transaction() as cur:
        cur.execute('UPDATE blister.auth_sessions SET revoked_at=clock_timestamp() WHERE id=%s AND revoked_at IS NULL RETURNING id',
                    (session.id,))
        if cur.fetchone():
            emit_transition(cur,'LOGOUT',session.id,source='SYSTEM',message='Logout completed',
                            actor=EventActor(id=session.user_id,name=session.username))
