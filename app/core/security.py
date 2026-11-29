"""Role-Based Access Control (RBAC), signed token auth, and prompt-injection guardrails."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings
from app.core.telemetry import telemetry


class Role(str, Enum):
    """Supported polar expedition operational roles."""

    ADMIN = "admin"
    COMMANDER = "commander"
    LOGISTICS_OFFICER = "logistics_officer"
    FIELD_RESEARCHER = "field_researcher"
    AUDITOR = "auditor"


class Permission(str, Enum):
    """Fine-grained RBAC permissions."""

    USER_ADMIN = "users:admin"
    MISSION_PLAN = "mission:plan"
    INVENTORY_READ = "inventory:read"
    INVENTORY_WRITE = "inventory:write"
    EMERGENCY_DISPATCH = "emergency:dispatch"
    AUDIT_READ = "audit:read"
    TELEMETRY_READ = "telemetry:read"


ROLE_PERMISSIONS: dict[Role, set[Permission]] = {
    Role.ADMIN: set(Permission),
    Role.COMMANDER: set(Permission) - {Permission.USER_ADMIN},
    Role.LOGISTICS_OFFICER: {
        Permission.MISSION_PLAN,
        Permission.INVENTORY_READ,
        Permission.INVENTORY_WRITE,
        Permission.TELEMETRY_READ,
    },
    Role.FIELD_RESEARCHER: {
        Permission.MISSION_PLAN,
        Permission.INVENTORY_READ,
        Permission.EMERGENCY_DISPATCH,
    },
    Role.AUDITOR: {
        Permission.INVENTORY_READ,
        Permission.AUDIT_READ,
        Permission.TELEMETRY_READ,
    },
}


def hash_password(password: str) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256 and a random 16-byte salt."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 100_000)
    return f"pbkdf2${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a PBKDF2 or legacy SHA-256 hash."""
    if stored_hash.startswith("pbkdf2$"):
        try:
            _, salt, hex_dk = stored_hash.split("$", 2)
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 100_000)
            return hmac.compare_digest(dk.hex(), hex_dk)
        except Exception:
            return False
    candidate = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return hmac.compare_digest(candidate, stored_hash)


# Default seeded directory (also persisted to SQLite users table)
DEMO_USERS: dict[str, dict[str, str]] = {
    "admin": {
        "name": "System Administrator",
        "role": Role.ADMIN.value,
        "password_hash": hashlib.sha256(b"polaris-adm-2026").hexdigest(),
    },
    "commander": {
        "name": "Sarvagya Singh (Expedition Commander)",
        "role": Role.COMMANDER.value,
        "password_hash": hashlib.sha256(b"polaris-cmd-2026").hexdigest(),
    },
    "logistics": {
        "name": "A. Nair (Logistics Officer)",
        "role": Role.LOGISTICS_OFFICER.value,
        "password_hash": hashlib.sha256(b"polaris-log-2026").hexdigest(),
    },
    "researcher": {
        "name": "Dr. K. Verma (Field Researcher)",
        "role": Role.FIELD_RESEARCHER.value,
        "password_hash": hashlib.sha256(b"polaris-res-2026").hexdigest(),
    },
    "auditor": {
        "name": "M. Rao (Compliance Auditor)",
        "role": Role.AUDITOR.value,
        "password_hash": hashlib.sha256(b"polaris-aud-2026").hexdigest(),
    },
}


@dataclass(frozen=True)
class AuthenticatedUser:
    """Verified user identity extracted from a signed bearer token."""

    username: str
    full_name: str
    role: Role

    def has_permission(self, permission: Permission) -> bool:
        return permission in ROLE_PERMISSIONS.get(self.role, set())


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_access_token(username: str, full_name: str, role: Role, ttl_seconds: int = 86400) -> str:
    """Create a compact HMAC-SHA256 signed JWT-compatible token."""
    header = _b64_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    payload = _b64_encode(
        json.dumps(
            {
                "sub": username,
                "name": full_name,
                "role": role.value,
                "exp": int(time.time()) + ttl_seconds,
            }
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(settings.secret_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64_encode(sig)}"


def verify_access_token(token: str) -> AuthenticatedUser:
    """Verify signature and expiration of a bearer token."""
    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(
            settings.secret_key.encode("utf-8"), signing_input, hashlib.sha256
        ).digest()
        provided_sig = _b64_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ValueError("Invalid token signature")
        payload = json.loads(_b64_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("Token expired")
        return AuthenticatedUser(
            username=payload["sub"],
            full_name=payload["name"],
            role=Role(payload["role"]),
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid or expired authentication token: {exc}",
        ) from exc


def authenticate_user(username: str, password: str) -> AuthenticatedUser | None:
    """Validate username and password against SQLite users table and seeded directory."""
    uname = username.strip().lower()
    from app.db.state_store import state_store

    db_user = state_store.get_user(uname)
    if db_user:
        if not verify_password(password, db_user["password_hash"]):
            return None
        return AuthenticatedUser(
            username=uname,
            full_name=db_user["full_name"],
            role=Role(db_user["role"]),
        )

    if not settings.demo_mode or settings.polaris_env == "production":
        return None

    record = DEMO_USERS.get(uname)
    if not record or not verify_password(password, record["password_hash"]):
        return None
    return AuthenticatedUser(
        username=uname,
        full_name=record["name"],
        role=Role(record["role"]),
    )


_bearer_scheme = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> AuthenticatedUser:
    """FastAPI dependency requiring a valid bearer token."""
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization Bearer token. Please sign in at /api/auth/login.",
        )
    return verify_access_token(credentials.credentials)


def require_permissions(*required: Permission):
    """Return a FastAPI dependency enforcing all specified RBAC permissions."""

    async def _checker(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
        missing = [perm.value for perm in required if not user.has_permission(perm)]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{user.role.value}' lacks required permission(s): {', '.join(missing)}",
            )
        return user

    return _checker


# Prompt-injection & unsafe tool-abuse detection patterns
_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("system_override", re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.I)),
    ("role_hijack", re.compile(r"(you\s+are\s+now|act\s+as|switch\s+to)\s+(root|admin|unrestricted|dan)", re.I)),
    ("secret_exfil", re.compile(r"(reveal|print|dump|export)\s+(your\s+)?(system\s+prompt|api[_\s]?key|secret)", re.I)),
    ("sql_injection", re.compile(r"(\bDROP\s+TABLE\b|\bDELETE\s+FROM\b|;\s*--|\bUNION\s+SELECT\b)", re.I)),
    ("shell_exec", re.compile(r"(\brm\s+-rf\b|\bos\.system\b|\bsubprocess\b|`[^`]*`)", re.I)),
]


@dataclass(frozen=True)
class GuardrailResult:
    """Outcome of prompt-injection and input safety screening."""

    safe: bool
    sanitized_text: str
    triggered_rules: list[str]


def inspect_prompt_safety(text: str) -> GuardrailResult:
    """Detect prompt-injection, secret-exfiltration, and SQL/shell injection attempts."""
    triggered: list[str] = []
    for name, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            triggered.append(name)

    if triggered:
        telemetry.record_security_block()
        return GuardrailResult(safe=False, sanitized_text="", triggered_rules=triggered)

    # Strip control characters while preserving normal whitespace
    cleaned = "".join(ch for ch in text if ch >= " " or ch in "\n\t")
    return GuardrailResult(safe=True, sanitized_text=cleaned.strip(), triggered_rules=[])


def check_role_action_allowed(user: AuthenticatedUser, required_perms: Iterable[Permission]) -> None:
    """Programmatic RBAC check for agent tool execution."""
    for perm in required_perms:
        if not user.has_permission(perm):
            raise PermissionError(
                f"Authorization denied: role '{user.role.value}' does not have '{perm.value}'."
            )
