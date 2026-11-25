"""A small patients service: the live traffic that a migration must not disturb.

Version 1 reads and writes `phone`. While the expand phase is deployed, a trigger copies each
write into `phone_e164`, so v1 needs no change. Version 2 (deployed before the contract
migration drops `phone`) reads and writes `phone_e164` directly.
"""

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from starlette.responses import JSONResponse

from shiftless.settings import get_settings


def normalize_phone(raw: str) -> str:
    """Same rules as the SQL normalize_phone() in the expand migration (tests check they agree)."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return "+91" + digits
    return "+" + digits


class PatientIn(BaseModel):
    mrn: str = Field(min_length=1, max_length=32)
    full_name: str = Field(min_length=1, max_length=200)
    phone: str = Field(min_length=7, max_length=32)
    email: EmailStr


class PatientPatch(BaseModel):
    phone: str | None = Field(default=None, min_length=7, max_length=32)
    email: EmailStr | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    app.state.version = settings.app_version
    app.state.engine = create_async_engine(
        settings.async_database_url, pool_size=20, max_overflow=0, pool_timeout=settings.pool_timeout_s
    )
    yield
    await app.state.engine.dispose()


app = FastAPI(title="shiftless patients", lifespan=lifespan)


@app.exception_handler(PoolTimeout)
async def pool_exhausted(_: Request, __: PoolTimeout) -> JSONResponse:
    # Every connection is stuck (e.g. queued behind a lock): shed load instead of queueing forever.
    return JSONResponse({"detail": "database busy"}, status_code=503)


async def conn(request: Request) -> AsyncIterator[AsyncConnection]:
    async with request.app.state.engine.begin() as connection:
        yield connection


DB = Annotated[AsyncConnection, Depends(conn)]


def _phone_col(request: Request) -> str:
    return "phone" if request.app.state.version == 1 else "phone_e164"


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/patients/{patient_id}")
async def get_patient(patient_id: int, request: Request, db: DB) -> dict:
    # Explicit column list, never SELECT *: an expand migration adding columns can't change the
    # response, and the contract step can drop a column the current version doesn't name.
    row = (
        (
            await db.execute(
                text(f"SELECT id, mrn, full_name, {_phone_col(request)} AS phone, email FROM patients WHERE id = :id"),
                {"id": patient_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(404, "patient not found")
    return dict(row)


@app.post("/patients", status_code=201)
async def create_patient(body: PatientIn, request: Request, db: DB) -> dict:
    phone = body.phone if request.app.state.version == 1 else normalize_phone(body.phone)
    new_id = (
        await db.execute(
            text(
                f"INSERT INTO patients (mrn, full_name, {_phone_col(request)}, email) "
                "VALUES (:mrn, :name, :phone, :email) RETURNING id"
            ),
            {"mrn": body.mrn, "name": body.full_name, "phone": phone, "email": body.email},
        )
    ).scalar_one()
    return {"id": new_id}


@app.patch("/patients/{patient_id}")
async def update_patient(patient_id: int, body: PatientPatch, request: Request, db: DB) -> dict:
    sets, params = [], {"id": patient_id}
    if body.phone is not None:
        sets.append(f"{_phone_col(request)} = :phone")
        params["phone"] = body.phone if request.app.state.version == 1 else normalize_phone(body.phone)
    if body.email is not None:
        sets.append("email = :email")
        params["email"] = body.email
    if not sets:
        raise HTTPException(422, "nothing to update")
    updated = await db.execute(
        text(f"UPDATE patients SET {', '.join(sets)}, updated_at = now() WHERE id = :id"), params
    )
    if updated.rowcount == 0:
        raise HTTPException(404, "patient not found")
    return {"id": patient_id}


@app.get("/patients")
async def find_by_email(email: str, request: Request, db: DB) -> list[dict]:
    rows = (
        await db.execute(
            text(f"SELECT id, mrn, full_name, {_phone_col(request)} AS phone, email FROM patients WHERE email = :e"),
            {"e": email},
        )
    ).mappings()
    return [dict(r) for r in rows]
