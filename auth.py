from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel
from jose import JWTError, jwt
from jose.exceptions import ExpiredSignatureError
from datetime import datetime, timedelta, timezone
from typing import Annotated
import bcrypt

from pymongo import MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
import os
from dotenv import load_dotenv

from mainmongo import get_database

load_dotenv()   # load variables from .env for local

# ======== CONFIG FOR JWT ========
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 120

# raised when SECRET_KEY is missing (main.py turns this into a 503)
class AuthConfigurationError(RuntimeError):
    pass

def _secret_key() -> str:
    # read at call time so a missing key fails loudly instead of signing tokens with an empty string
    key = os.getenv("SECRET_KEY")
    if not key:
        raise AuthConfigurationError("SECRET_KEY must be set to use authentication.")
    return key

# ======== PASSWORD HASHING - BCRYPT HELPERS ========
def hash_password(password: str) -> str:
    hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
    return hashed.decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"), 
            hashed_password.encode("utf-8")
        )
    except ValueError:
        # malformed hash or password longer than bcrypt's byte limit
        return False

def create_access_token(email: str, user_id: str | None = None) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    claims = {
        "sub": email,
        "exp": expire
    }
    if user_id:
        claims["uid"] = user_id   # read by the chat server (it has no database)
    return jwt.encode(claims, _secret_key(), algorithm=ALGORITHM)


# ======== OAUTH2 SCHEME / JWT ========
# tokenUrl="login" lets Swagger's "Authorize" button call POST /login
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")


# ======== MONGODB USER COLLECTION ========
def get_users_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["users"]

UsersCollection = Annotated[Collection, Depends(get_users_collection)]


# ======== CURRENT-USER DEPENDENCY ========
def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    users: UsersCollection,
) -> dict:
    """Decode the Bearer token and return the user's MongoDB document."""
    unauthorized = {"headers": {"WWW-Authenticate": "Bearer"}}
    try:
        payload = jwt.decode(token, _secret_key(), algorithms=[ALGORITHM])
    except ExpiredSignatureError:  # must come before JWTError (it's a subclass)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token expired", **unauthorized)
    except JWTError:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token", **unauthorized)

    email = payload.get("sub")
    if not email:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token", **unauthorized)

    user = users.find_one({"email": email})
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not found", **unauthorized)
    return user


# use as a parameter type:  def route(current_user: CurrentUser)
CurrentUser = Annotated[dict, Depends(get_current_user)]

