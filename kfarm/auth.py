"""Passwords, session and agent authentication, and ownership checks."""

import re
from uuid import UUID

from argon2 import PasswordHasher
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import connect
from .domain import digest, token


HASHER = PasswordHasher(time_cost=3, memory_cost=32768, parallelism=2)
DUMMY_PASSWORD = HASHER.hash(token())
BEARER = HTTPBearer(auto_error=False)


def find_token(auth):
    if not auth or not re.fullmatch(r"[A-Za-z0-9_-]{43}", auth.credentials):
        raise HTTPException(401, "Требуется токен")
    return digest(auth.credentials)


def user(auth: HTTPAuthorizationCredentials = Depends(BEARER)):
    hashed = find_token(auth)
    with connect() as db:
        account = db.execute("""SELECT u.id,u.username,r.role FROM sessions s JOIN users u ON u.id=s.user_id
         JOIN user_roles r ON r.user_id=u.id WHERE s.token_hash=%s AND s.expires_at>now()""", [hashed]).fetchone()
    if not account:
        raise HTTPException(401, "Сессия истекла")
    return account


def operator(account=Depends(user)):
    if account["role"] not in {"operator", "administrator"}:
        raise HTTPException(403, "Требуется роль оператора")
    return account


def administrator(account=Depends(user)):
    if account["role"] != "administrator":
        raise HTTPException(403, "Требуется роль администратора")
    return account


def principal(worker_id: UUID, auth: HTTPAuthorizationCredentials = Depends(BEARER)):
    with connect() as db:
        record = db.execute("SELECT * FROM workers WHERE id=%s AND token_hash=%s",
                            [worker_id, find_token(auth)]).fetchone()
    if not record:
        raise HTTPException(401, "Требуется токен агента")
    return record


def own_job(db, job_id, who):
    job = db.execute("SELECT * FROM jobs WHERE id=%s AND (owner=%s OR %s)", [job_id, who["id"], who["role"] == "administrator"]).fetchone()
    if not job:
        raise HTTPException(404, "Задание не найдено")
    return job


def own_worker(db, worker_id, who):
    worker = db.execute("SELECT * FROM workers WHERE id=%s AND (owner=%s OR %s)", [worker_id, who["id"], who["role"] == "administrator"]).fetchone()
    if not worker:
        raise HTTPException(404, "ВМ не найдена")
    return worker


def worker_ids(db, ids, account):
    workers = set(ids)
    count = db.execute("SELECT count(*) AS n FROM workers WHERE id=ANY(%s) AND owner=%s",
                       [list(workers), account["id"]]).fetchone()["n"]
    if count != len(workers):
        raise HTTPException(422, "Выберите ВМ из своего парка")
    return workers


def collection_owner(owner_id, account):
    if account["role"] == "administrator":
        return owner_id
    if owner_id is not None and owner_id != account["id"]:
        raise HTTPException(403, "Доступен только ваш кабинет")
    return account["id"]
