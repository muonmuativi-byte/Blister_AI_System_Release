"""Small authentication contracts and library-backed Argon2id password hashing."""
import hashlib
import secrets
from functools import lru_cache
from typing import Literal
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from pydantic import Field, SecretStr, field_validator
from core.models import Model

Role = Literal['OBSERVER','MANAGER']
HASHER = PasswordHasher()  # Argon2id, library-generated salt and maintained defaults.


class LoginInput(Model):
    username: str = Field(min_length=3,max_length=64,pattern=r'^[A-Za-z0-9_.-]+$')
    password: SecretStr = Field(min_length=1,max_length=128)

    @field_validator('username')
    @classmethod
    def canonical(cls,value):
        return value.lower()


class NewUser(LoginInput):
    role: Role
    password: SecretStr = Field(min_length=6,max_length=128)


def hash_password(password):
    return HASHER.hash(password)


@lru_cache(maxsize=1)
def dummy_hash():
    return hash_password(secrets.token_urlsafe(32))


def verify_password(encoded,password):
    try:
        return HASHER.verify(encoded or dummy_hash(),password)
    except (VerificationError,InvalidHashError):
        return False


def token_digest(token):
    # SHA256 is used only for a random 256-bit session token, never for passwords.
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def csrf_for(token):
    return hashlib.sha256(('csrf:'+token).encode('ascii')).hexdigest()
