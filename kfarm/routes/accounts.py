"""Account registration, session management and audit."""

from uuid import uuid4

from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request

from ..auth import administrator, BEARER, DUMMY_PASSWORD, find_token, HASHER, user
from ..config import registration_enabled
from ..db import audit, connect
from ..domain import digest, token
from ..models import Login, Registration


router = APIRouter()


@router.get("/api/registration")
def registration_settings():
    return {"enabled": registration_enabled()}


@router.post("/api/registration", status_code=201)
def register_account(data: Registration, request: Request):
    if not registration_enabled():
        raise HTTPException(403, "Самостоятельная регистрация отключена")
    remote = request.client.host if request.client else "unknown"
    with connect() as db:
        allowed = db.execute("""INSERT INTO rate_clock(key,next_at) VALUES (%s,now()+interval '5 seconds')
            ON CONFLICT(key) DO UPDATE SET next_at=EXCLUDED.next_at
            WHERE rate_clock.next_at<=now() RETURNING key""", ["signup:" + digest(remote)]).fetchone()
    if not allowed:
        raise HTTPException(429, "Подождите несколько секунд перед повторной регистрацией")
    uid, name = uuid4(), data.username.lower()
    password_hash = HASHER.hash(data.password)
    with connect() as db:
        row = db.execute("""INSERT INTO users VALUES (%s,%s,%s) ON CONFLICT(username) DO NOTHING RETURNING id""",
                         [uid, name, password_hash]).fetchone()
        if not row:
            raise HTTPException(409, "Логин уже занят")
        db.execute("INSERT INTO user_roles VALUES (%s,'operator')", [uid])
        audit(db, uid, "register")
    return {"username": name}


@router.post("/api/login")
def login(data: Login, request: Request):
    remote = request.client.host if request.client else "unknown"
    key = "login:" + digest(remote)
    name = data.username.strip().lower()
    with connect() as db:
        allowed = db.execute("""INSERT INTO rate_clock(key,next_at) VALUES (%s,now()+interval '1 second')
          ON CONFLICT(key) DO UPDATE SET next_at=EXCLUDED.next_at WHERE rate_clock.next_at<=now() RETURNING key""",
          [key]).fetchone()
        if not allowed:
            raise HTTPException(429, "Подождите секунду перед повторным входом")
        account = db.execute("""SELECT u.*,r.role FROM users u JOIN user_roles r ON r.user_id=u.id
                                WHERE u.username=%s""", [name]).fetchone()
    try:
        HASHER.verify(account["password_hash"] if account else DUMMY_PASSWORD, data.password)
    except VerifyMismatchError:
        account = None
    if not account:
        raise HTTPException(401, "Неверный логин или пароль")
    bearer = token()
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE expires_at<now()")
        db.execute("INSERT INTO sessions VALUES (%s,%s,now()+interval '8 hours')",
                   [digest(bearer), account["id"]])
        audit(db, account["id"], "login")
    return {"token": bearer, "username": account["username"], "role": account["role"]}


@router.get("/api/me")
def me(account=Depends(user)):
    return account


@router.post("/api/logout")
def logout(account=Depends(user), auth=Depends(BEARER)):
    with connect() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=%s", [find_token(auth)])
        audit(db, account["id"], "logout")
    return {"ok": True}


@router.get("/api/audit")
def audit_history(account=Depends(user)):
    with connect() as db:
        return db.execute("SELECT * FROM audit_log WHERE user_id=%s ORDER BY id DESC LIMIT 200",
                          [account["id"]]).fetchall()


@router.get("/api/users")
def accounts(account=Depends(administrator)):
    with connect() as db:
        return db.execute("""SELECT u.id, u.username, r.role FROM users u
                             JOIN user_roles r ON r.user_id=u.id ORDER BY u.username""").fetchall()
