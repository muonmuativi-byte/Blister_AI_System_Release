"""User and password management tool for Blister AI SCADA system.
Usage:
    python scripts/manage_users.py list
    python scripts/manage_users.py create <username> [--role MANAGER|OBSERVER] [--password <password>]
    python scripts/manage_users.py set-password <username> [--password <password>]
"""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import argparse
import getpass
from uuid import uuid4
from database.connection import transaction
from core.auth import hash_password, NewUser


def list_users():
    with transaction(readonly=True) as cur:
        cur.execute("SELECT id, username, role, is_active, last_login_at FROM blister.users ORDER BY username")
        rows = cur.fetchall()
    print("\n--- DANH SACH TAI KHOAN SCADA ---")
    for r in rows:
        print(f"Username: {r[1]:<20} | Role: {r[2]:<10} | Active: {r[3]} | Last login: {r[4]}")
    print("---------------------------------\n")


def create_user(username, password=None, role='MANAGER'):
    username = username.strip().lower()
    if not password:
        password = getpass.getpass(f"Nhập mật khẩu cho '{username}' (tối thiểu 6 ký tự): ")
    if len(password) < 6:
        print("LỖI: Mật khẩu phải có độ dài tối thiểu 6 ký tự để đảm bảo chuẩn an toàn Argon2id!")
        sys.exit(1)

    hashed = hash_password(password)
    uid = str(uuid4())
    with transaction() as cur:
        cur.execute("SELECT id FROM blister.users WHERE username=%s", (username,))
        if cur.fetchone():
            print(f"LỖI: Tài khoản '{username}' đã tồn tại!")
            sys.exit(1)
        cur.execute(
            "INSERT INTO blister.users (id, username, password_hash, role, is_active) VALUES (%s, %s, %s, %s, true)",
            (uid, username, hashed, role)
        )
    print(f"THÀNH CÔNG: Đã tạo tài khoản '{username}' (Quyền: {role})!")


def set_password(username, password=None):
    username = username.strip().lower()
    with transaction(readonly=True) as cur:
        cur.execute("SELECT id FROM blister.users WHERE username=%s", (username,))
        row = cur.fetchone()
        if not row:
            print(f"LỖI: Không tìm thấy tài khoản '{username}'!")
            sys.exit(1)
        uid = str(row[0])

    if not password:
        password = getpass.getpass(f"Nhập mật khẩu mới cho '{username}' (tối thiểu 6 ký tự): ")
    if len(password) < 6:
        print("LỖI: Mật khẩu phải có độ dài tối thiểu 6 ký tự để đảm bảo chuẩn an toàn Argon2id!")
        sys.exit(1)

    hashed = hash_password(password)
    with transaction() as cur:
        cur.execute("UPDATE blister.users SET password_hash=%s WHERE id=%s", (hashed, uid))
    print(f"THÀNH CÔNG: Đã đổi mật khẩu cho tài khoản '{username}'!")


def main():
    parser = argparse.ArgumentParser(description="Quản lý tài khoản SCADA Blister AI")
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("list", help="Liệt kê tài khoản")

    create_p = subparsers.add_parser("create", help="Tạo tài khoản mới")
    create_p.add_argument("username", help="Tên đăng nhập")
    create_p.add_argument("--password", "-p", help="Mật khẩu (nếu không truyền sẽ nhập ẩn)")
    create_p.add_argument("--role", "-r", default="MANAGER", choices=["MANAGER", "OBSERVER"], help="Vai trò")

    setpw_p = subparsers.add_parser("set-password", help="Đổi mật khẩu")
    setpw_p.add_argument("username", help="Tên đăng nhập")
    setpw_p.add_argument("--password", "-p", help="Mật khẩu mới (nếu không truyền sẽ nhập ẩn)")

    args = parser.parse_args()
    if args.command == "list":
        list_users()
    elif args.command == "create":
        create_user(args.username, args.password, args.role)
    elif args.command == "set-password":
        set_password(args.username, args.password)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
