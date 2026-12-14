from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import getpass
import hashlib
from pathlib import Path
import re
import secrets
import string
import sys

from werkzeug.security import check_password_hash, generate_password_hash

from ..database import (
    BaseStateDatabase,
    StateDatabase,
    create_state_database,
    load_database_config,
)


SESSION_COOKIE = "dagrunner_session"
SESSION_HOURS = 36
API_TOKEN_PREFIX = "dagr_"
FAILED_ATTEMPT_LIMIT = 3
IP_BLOCK_MINUTES = 10
CLIENT_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
PASSWORD_HASH_METHOD = "pbkdf2:sha256:600000"


@dataclass(frozen=True)
class LoginResult:
    status: str
    token: str | None = None
    expires_at: datetime | None = None
    remaining_attempts: int = 0
    retry_after: int = 0


class AuthService:
    def __init__(self, database: BaseStateDatabase):
        self.database = database
        self._dummy_hash = generate_password_hash(
            "0" * 64, method=PASSWORD_HASH_METHOD
        )

    def context(self, token: str | None) -> dict | None:
        """Return the signed-in user, account flags and workflow grants.

        The session, user row and grants are read in a single query so the
        per-request authorization check stays at one round trip.
        """
        if not token:
            return None
        token_hash = _token_hash(token)
        rows = self.database.get_auth_context(token_hash)
        if not rows:
            return None
        expires_at = _parse_time(rows[0]["expires_at"])
        if expires_at <= _now():
            self.database.delete_auth_session(token_hash)
            return None
        username = str(rows[0]["username"])
        if not rows[0]["enabled"]:
            self.database.delete_auth_session(token_hash)
            return None
        return {
            "username": username,
            "enabled": bool(rows[0]["enabled"]),
            "unrestricted": bool(rows[0]["unrestricted"]),
            "permissions": {
                row["workflow_key"]: row["permission"]
                for row in rows
                if row["workflow_key"] is not None
            },
        }

    def authenticate(self, token: str | None) -> str | None:
        context = self.context(token)
        return context["username"] if context is not None else None

    def login(self, username: str, client_hash: str, ip_address: str) -> LoginResult:
        now = _now()
        blocked_for = self._blocked_seconds(ip_address, now)
        if blocked_for > 0:
            return LoginResult("blocked", retry_after=blocked_for)

        normalized_hash = client_hash.strip().lower()
        user = self.database.get_user(username) if 1 <= len(username) <= 64 else None
        enabled = bool(user["enabled"]) if user is not None else False
        stored_hash = user["password_hash"] if user is not None else self._dummy_hash
        valid_shape = bool(CLIENT_HASH_PATTERN.fullmatch(normalized_hash))
        password_matches = check_password_hash(
            stored_hash, normalized_hash if valid_shape else "0" * 64
        )
        if user is None or not enabled or not valid_shape or not password_matches:
            block_until = now + timedelta(minutes=IP_BLOCK_MINUTES)
            attempts, blocked_until = self.database.record_login_failure(
                ip_address,
                now=now.isoformat(timespec="seconds"),
                blocked_until=block_until.isoformat(timespec="seconds"),
                block_after=FAILED_ATTEMPT_LIMIT,
            )
            if blocked_until:
                return LoginResult(
                    "blocked", retry_after=IP_BLOCK_MINUTES * 60
                )
            return LoginResult(
                "invalid",
                remaining_attempts=max(0, FAILED_ATTEMPT_LIMIT - attempts),
            )

        self.database.clear_login_failures(ip_address)
        self.database.record_login(username)
        token = secrets.token_urlsafe(48)
        expires_at = now + timedelta(hours=SESSION_HOURS)
        self.database.create_auth_session(
            _token_hash(token),
            username,
            expires_at.isoformat(timespec="seconds"),
        )
        return LoginResult("success", token=token, expires_at=expires_at)

    def logout(self, token: str | None) -> None:
        if token:
            self.database.delete_auth_session(_token_hash(token))

    def api_token_context(self, token: str | None) -> dict | None:
        """Authenticate a long-lived Bearer API token and load workflow grants."""
        if not token:
            return None
        token_hash = _token_hash(token)
        rows = self.database.get_api_token_context(token_hash)
        if not rows:
            return None
        first = rows[0]
        if first["revoked"] or not first["enabled"]:
            return None
        expires_raw = first["expires_at"]
        if expires_raw:
            if _parse_time(expires_raw) <= _now():
                return None
        try:
            self.database.touch_api_token(token_hash)
        except Exception:  # noqa: BLE001
            pass
        return {
            "username": str(first["username"]),
            "enabled": bool(first["enabled"]),
            "unrestricted": bool(first["unrestricted"]),
            "permissions": {
                row["workflow_key"]: row["permission"]
                for row in rows
                if row["workflow_key"] is not None
            },
        }

    def create_api_token(
        self,
        username: str,
        *,
        name: str = "",
        expires_days: int | None = None,
    ) -> dict:
        """Issue a new Bearer API token bound to an existing enabled user."""
        user = self.database.get_user(username)
        if user is None:
            raise ValueError(f"user not found: {username}")
        if not user["enabled"]:
            raise ValueError(f"user is disabled: {username}")
        expires_at: str | None = None
        if expires_days is not None:
            if expires_days <= 0:
                raise ValueError("expires_days must be a positive integer")
            expires_at = (_now() + timedelta(days=expires_days)).isoformat(
                timespec="seconds"
            )
        token_id = f"tok_{secrets.token_hex(8)}"
        raw_token = f"{API_TOKEN_PREFIX}{secrets.token_urlsafe(36)}"
        self.database.create_api_token(
            token_id,
            _token_hash(raw_token),
            username,
            name=name.strip(),
            expires_at=expires_at,
        )
        return {
            "token_id": token_id,
            "token": raw_token,
            "username": username,
            "name": name.strip(),
            "expires_at": expires_at,
        }

    def list_api_tokens(self, username: str | None = None) -> list[dict]:
        rows = self.database.list_api_tokens(username)
        return [
            {
                "token_id": row["token_id"],
                "username": row["username"],
                "name": row["name"],
                "created_time": row["created_time"],
                "expires_at": row["expires_at"],
                "last_used_time": row["last_used_time"],
                "revoked": bool(row["revoked"]),
            }
            for row in rows
        ]

    def revoke_api_token(self, token_id: str) -> bool:
        return self.database.revoke_api_token(token_id)

    def _blocked_seconds(self, ip_address: str, now: datetime) -> int:
        attempt = self.database.get_login_attempt(ip_address)
        if attempt is None or not attempt["blocked_until"]:
            return 0
        blocked_until = _parse_time(attempt["blocked_until"])
        if blocked_until <= now:
            self.database.clear_login_failures(ip_address)
            return 0
        return max(1, int((blocked_until - now).total_seconds()))


def client_password_hash(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def store_password(
    database: BaseStateDatabase,
    username: str,
    password: str,
    *,
    unrestricted: bool = True,
) -> None:
    if len(password) < 16:
        raise ValueError("password must contain at least 16 characters")
    password_hash = generate_password_hash(
        client_password_hash(password), method=PASSWORD_HASH_METHOD
    )
    database.upsert_user(username, password_hash, unrestricted=unrestricted)


def store_password_hash(
    database: BaseStateDatabase, username: str, client_hash: str
) -> None:
    """Store an already client-hashed password without touching account state."""
    password_hash = generate_password_hash(client_hash, method=PASSWORD_HASH_METHOD)
    database.update_password(username, password_hash)


def valid_client_hash(value: object) -> bool:
    return bool(CLIENT_HASH_PATTERN.fullmatch(str(value or "").strip().lower()))


def verify_password(
    database: BaseStateDatabase, username: str, client_hash: str
) -> bool:
    user = database.get_user(username)
    if user is None:
        return False
    return check_password_hash(user["password_hash"], client_hash)


def ensure_admin_account(
    database: BaseStateDatabase, username: str = "admin"
) -> str | None:
    """Create the admin account when it is missing.

    Returns the generated one-time password, or ``None`` when the account
    already exists.
    """
    if database.get_user(username) is not None:
        return None
    password = generate_complex_password()
    store_password(database, username, password, unrestricted=True)
    return password


def generate_complex_password(length: int = 28) -> str:
    if length < 16:
        raise ValueError("generated password length must be at least 16")
    groups = (
        string.ascii_lowercase,
        string.ascii_uppercase,
        string.digits,
        "!@#$%&*+-=?",
    )
    characters = [secrets.choice(group) for group in groups]
    alphabet = "".join(groups)
    characters.extend(secrets.choice(alphabet) for _ in range(length - len(characters)))
    secrets.SystemRandom().shuffle(characters)
    return "".join(characters)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now().astimezone()


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure a DAG Runner login account")
    parser.add_argument("--db", type=Path, default=Path("var") / "scheduler.db")
    parser.add_argument(
        "--db-config",
        type=Path,
        default=None,
        help="startup YAML config; reads its db entry (SQLite path or MySQL 8 mapping)",
    )
    parser.add_argument("--username", default="admin")
    parser.add_argument(
        "--generate",
        "--reset",
        action="store_true",
        dest="generate",
        help="generate and print a strong password instead of prompting (--reset is an alias)",
    )
    parser.add_argument(
        "--create-token",
        action="store_true",
        help="create a Bearer API token for --username (prints the secret once)",
    )
    parser.add_argument(
        "--token-name",
        default="",
        help="optional label when creating an API token (e.g. 'mcp-agent')",
    )
    parser.add_argument(
        "--expires-days",
        type=int,
        default=None,
        help="optional expiration in days for --create-token (omit for non-expiring)",
    )
    parser.add_argument(
        "--list-tokens",
        action="store_true",
        help="list API tokens (filtered by --username if explicitly given, else all)",
    )
    parser.add_argument(
        "--revoke-token",
        default=None,
        metavar="TOKEN_ID",
        help="revoke an API token by its token_id",
    )
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", args.username):
        parser.error("username may contain only letters, digits, _, . and -")

    if args.db_config is not None:
        database = create_state_database(load_database_config(args.db_config))
    else:
        database = StateDatabase(args.db)

    if args.create_token or args.list_tokens or args.revoke_token:
        auth_service = AuthService(database)
        if args.create_token:
            try:
                created = auth_service.create_api_token(
                    args.username,
                    name=args.token_name,
                    expires_days=args.expires_days,
                )
            except ValueError as exc:
                parser.error(str(exc))
            print(f"token_id: {created['token_id']}")
            print(f"username: {created['username']}")
            if created["name"]:
                print(f"name: {created['name']}")
            if created["expires_at"]:
                print(f"expires_at: {created['expires_at']}")
            print(f"token: {created['token']}")
            return 0
        if args.revoke_token:
            if not auth_service.revoke_api_token(args.revoke_token):
                parser.error(f"token not found or already revoked: {args.revoke_token}")
            print(f"revoked token: {args.revoke_token}")
            return 0
        # --list-tokens
        raw_argv = argv if argv is not None else sys.argv[1:]
        has_username = any(
            arg == "--username" or arg.startswith("--username=") for arg in raw_argv
        )
        filter_user = args.username if has_username else None
        tokens = auth_service.list_api_tokens(filter_user)
        if not tokens:
            print("no api tokens")
            return 0
        for item in tokens:
            status = "revoked" if item["revoked"] else "active"
            exp = item["expires_at"] or "never"
            used = item["last_used_time"] or "-"
            label = f" ({item['name']})" if item["name"] else ""
            print(
                f"{item['token_id']}  user={item['username']}{label}  "
                f"status={status}  expires={exp}  last_used={used}"
            )
        return 0

    if args.generate:
        password = generate_complex_password()
    else:
        password = getpass.getpass("Password: ")
        confirmation = getpass.getpass("Confirm password: ")
        if password != confirmation:
            parser.error("password confirmation does not match")
    try:
        store_password(database, args.username, password)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"configured account: {args.username}")
    if args.generate:
        print(f"password: {password}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
