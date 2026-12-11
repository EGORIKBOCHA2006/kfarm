import argparse
import getpass
import json
import re
from uuid import uuid4

from .auth import HASHER
from .config import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH
from .db import connect, migrate
from .domain import digest, storage_root, token


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate")
    account = commands.add_parser("user")
    account.add_argument("username")
    account.add_argument("--role", choices=["administrator", "viewer", "operator"], default="operator")
    account.add_argument("--update", action="store_true", help="сменить пароль и роль, завершить сессии")
    enroll = commands.add_parser("enroll")
    enroll.add_argument("owner")
    enroll.add_argument("name")
    enroll.add_argument("--storage", default="/srv/kfarm")
    enroll.add_argument("--threads", type=int, choices=range(1, 129), metavar="1..128")
    enroll.add_argument("--min-disk-mb", type=int, default=128)
    enroll.add_argument("--min-ram-mb", type=int, default=128)
    enroll.add_argument("--rate", type=int, choices=range(1, 251), default=20, metavar="1..250")
    args = parser.parse_args()
    migrate()
    with connect() as db:
        if args.command == "user":
            name = args.username.lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{2,79}", name):
                parser.error("Логин должен содержать 3–80 букв ASCII, цифр, точек, дефисов или подчёркиваний")
            password = getpass.getpass("Пароль аккаунта: ")
            if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
                parser.error(f"Длина пароля от {MIN_PASSWORD_LENGTH} до {MAX_PASSWORD_LENGTH} символов")
            if args.update:
                record = db.execute("UPDATE users SET password_hash=%s WHERE username=%s RETURNING id",
                                    [HASHER.hash(password), name]).fetchone()
                if not record:
                    parser.error("Пользователь не найден")
                uid = record["id"]
                db.execute("UPDATE user_roles SET role=%s WHERE user_id=%s", [args.role, uid])
                db.execute("DELETE FROM sessions WHERE user_id=%s", [uid])
            else:
                uid = uuid4()
                created = db.execute(
                    """INSERT INTO users(id, username, password_hash) VALUES (%s,%s,%s)
                       ON CONFLICT (username) DO NOTHING RETURNING id""",
                    [uid, name, HASHER.hash(password)],
                ).fetchone()
                if created is None:
                    parser.error(f"Аккаунт {name} уже существует. Для смены пароля добавьте --update.")
                db.execute("INSERT INTO user_roles VALUES (%s,%s)", [uid, args.role])
        elif args.command == "enroll":
            owner = db.execute("SELECT id FROM users WHERE username=%s", [args.owner.lower()]).fetchone()
            if not owner or not 1 <= len(args.name) <= 80 or min(args.min_disk_mb, args.min_ram_mb) < 0:
                parser.error("Проверьте владельца, имя и пороги")
            wid, secret = uuid4(), token()
            db.execute("""INSERT INTO workers(id,owner,name,storage_path,min_disk_bytes,min_ram_bytes,
                threads,request_rps,token_hash,provision_state) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'manual')""",
                [wid, owner["id"], args.name, storage_root(args.storage), args.min_disk_mb * 1024**2,
                 args.min_ram_mb * 1024**2, args.threads, args.rate, digest(secret)])
            db.commit()
            print(json.dumps({"worker_id": str(wid), "token": secret}))


if __name__ == "__main__":
    main()
