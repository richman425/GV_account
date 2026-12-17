from __future__ import annotations

import asyncio
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import parse_qs, quote

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, field_validator
from starlette.middleware.base import BaseHTTPMiddleware

from auth import clear_auth_cookie, credentials_match, current_user, is_authed, safe_next, set_auth_cookie
from config import ROOT
from live import LiveHub
from store import RowStore
from users import has_any_user

STATIC = ROOT / "static"
DATA_FILE = ROOT / "data" / "accounts.json"
CLIENTS_FILE = ROOT / "data" / "clients.json"
templates = Jinja2Templates(directory=str(ROOT / "templates"))
# Changes every restart, so browsers fetch fresh app.css / common.js after an update.
templates.env.globals["static_v"] = str(int(time.time()))


# ---- GV accounts ------------------------------------------------------------------
FIELDS = ("email", "password", "seed", "phone", "doc", "job_info", "job_name", "job_city", "job_link")


class AccountIn(BaseModel):
    email: str = ""
    password: str = ""
    seed: str = ""
    phone: str = ""
    doc: str = ""  # date of creation, "YYYY-MM-DD HH:MM"
    job_info: str = ""
    job_name: str = ""
    job_city: str = ""
    job_link: str = ""

    @field_validator("doc")
    @classmethod
    def _doc_to_minute(cls, value: str) -> str:
        """Store DOC as 'YYYY-MM-DD HH:MM' (seconds dropped)."""
        value = value.strip().replace("T", " ")
        if not value:
            return value
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(value, fmt).strftime("%Y-%m-%d %H:%M")
            except ValueError:
                continue
        raise ValueError("DOC needs a date and time, like 2026-12-11 14:37.")


class StatusIn(BaseModel):
    active: bool


JOB_STATUSES = ("unset", "yes", "no")  # shown as ○ (not set yet), ✓ and ✗


class JobStatusIn(BaseModel):
    job_status: str

    @field_validator("job_status", mode="before")
    @classmethod
    def _known(cls, value):
        value = str(value or "").strip().lower() or "unset"
        if value not in JOB_STATUSES:
            raise ValueError("Job status must be unset, yes or no.")
        return value


# ---- Clients ----------------------------------------------------------------------
CLIENT_FIELDS = (
    "first_name", "last_name", "birthday", "location", "phone", "telegram", "info", "status",
    "manager_gv", "manager_name",
)
CLIENT_STATUSES = ("low", "medium", "high")


class ClientIn(BaseModel):
    first_name: str = ""
    last_name: str = ""
    birthday: str = ""  # "YYYY-MM-DD" or ""
    location: str = ""
    phone: str = ""
    telegram: str = ""
    info: str = ""
    status: str = "low"  # one of CLIENT_STATUSES
    manager_gv: str = ""  # id of a GV account, or "" for none
    manager_name: str = ""

    @field_validator("birthday")
    @classmethod
    def _birthday_is_date(cls, value: str) -> str:
        value = value.strip()
        if value:
            try:
                value = datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                raise ValueError("Birthday must be a date like 1990-05-21.")
        return value

    @field_validator("status")
    @classmethod
    def _status_is_known(cls, value: str) -> str:
        value = value.strip().lower() or "low"
        if value not in CLIENT_STATUSES:
            raise ValueError("Status must be low, medium or high.")
        return value


class ClientStatusIn(BaseModel):
    status: str

    _check = field_validator("status")(ClientIn._status_is_known.__func__)


# ---- Candidates -------------------------------------------------------------------
CANDIDATE_FIELDS = ("gv", "phone", "channels", "availability")
CHANNELS = ("text", "voicemail", "call")
AVAILABILITY = ("not_available", "unknown", "available")


def _channels(value) -> str:
    """Contact channels as a comma list in fixed order, e.g. "text,call". At least one is required."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    chosen = {str(item).strip().lower() for item in items if str(item).strip()}
    unknown = chosen - set(CHANNELS)
    if unknown:
        raise ValueError("Contact channel must be text, voicemail or call.")
    if not chosen:
        raise ValueError("Pick at least one contact channel.")
    return ",".join(c for c in CHANNELS if c in chosen)


def _gv_ids(value) -> str:
    """GV account ids as a comma list, duplicates dropped, order kept."""
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    out: list[str] = []
    for item in items:
        item = str(item).strip()
        if item and item not in out:
            out.append(item)
    return ",".join(out)


def phone_key(phone: str) -> str:
    """Digits that identify a phone number: the last 10 digits (so "+1" and formatting don't matter).
    Numbers with fewer than 7 digits get no key and are never treated as the same number."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 10:
        return digits[-10:]
    return digits if len(digits) >= 7 else ""


def _availability(value: str) -> str:
    value = str(value or "").strip().lower().replace(" ", "_") or "unknown"
    if value not in AVAILABILITY:
        raise ValueError("Availability must be not available, unknown or available.")
    return value


class CandidateIn(BaseModel):
    gv: str = ""  # comma list of GV account ids (every account that contacted this number), or ""
    phone: str = ""
    channels: str = "text"
    availability: str = "unknown"

    _gv = field_validator("gv", mode="before")(lambda cls, v: _gv_ids(v))
    _ch = field_validator("channels", mode="before")(lambda cls, v: _channels(v))
    _av = field_validator("availability", mode="before")(lambda cls, v: _availability(v))


class ChannelsIn(BaseModel):
    channels: str

    _ch = field_validator("channels", mode="before")(lambda cls, v: _channels(v))


class AvailabilityIn(BaseModel):
    availability: str

    _av = field_validator("availability", mode="before")(lambda cls, v: _availability(v))


store = RowStore(DATA_FILE, FIELDS, {"active": True, "job_status": "unset"})  # GV accounts (name kept for import scripts)
clients = RowStore(CLIENTS_FILE, CLIENT_FIELDS)
candidates = RowStore(ROOT / "data" / "candidates.json", CANDIDATE_FIELDS)
# Fields that count as "something filled in" (status always has a value, so it does not count).
CLIENT_TEXT_FIELDS = tuple(f for f in CLIENT_FIELDS if f != "status")
hub = LiveHub({"accounts": store, "clients": clients, "candidates": candidates})


@asynccontextmanager
async def lifespan(_app: FastAPI):
    watcher = asyncio.create_task(hub.watch())
    try:
        yield
    finally:
        watcher.cancel()


class LoginRequired(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path == "/login" or path == "/favicon.ico" or path.startswith("/static/"):
            return await call_next(request)
        if is_authed(request):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"error": "Login required"}, status_code=401)
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse("/login?next=" + quote(safe_next(target), safe=""), status_code=303)


app = FastAPI(
    title="GV account management", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
)
app.add_middleware(LoginRequired)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(STATIC / "favicon.ico")


NOT_CONFIGURED = "No users yet. Add a username and password to the .env file, then try again."


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/"):
    destination = safe_next(next)
    if is_authed(request):
        return RedirectResponse(destination, status_code=303)
    error = None if has_any_user() else NOT_CONFIGURED
    return templates.TemplateResponse(
        request, "login.html", {"error": error, "next": destination, "username": ""}
    )


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
    destination = safe_next((form.get("next") or ["/"])[0])
    username = (form.get("username") or [""])[0]
    if credentials_match(username, (form.get("password") or [""])[0]):
        response = RedirectResponse(destination, status_code=303)
        set_auth_cookie(response, username.strip())
        return response
    await asyncio.sleep(0.4)
    error = "That username or password is not correct." if has_any_user() else NOT_CONFIGURED
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "next": destination, "username": username},
        status_code=401,
    )


@app.post("/logout")
async def logout(request: Request):
    response = RedirectResponse("/login", status_code=303)
    clear_auth_cookie(response)
    return response


# ---- Pages ------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def accounts_page(request: Request):
    return templates.TemplateResponse(
        request, "index.html", {"user": current_user(request), "page": "accounts"}
    )


@app.get("/candidates", response_class=HTMLResponse)
async def candidates_page(request: Request):
    return templates.TemplateResponse(
        request, "candidates.html", {"user": current_user(request), "page": "candidates"}
    )


@app.get("/clients", response_class=HTMLResponse)
async def clients_page(request: Request):
    return templates.TemplateResponse(
        request, "clients.html", {"user": current_user(request), "page": "clients"}
    )


# ---- GV account API ---------------------------------------------------------------
def _require_some_text(body: BaseModel, fields: tuple[str, ...], message: str) -> None:
    if not any(str(getattr(body, key)).strip() for key in fields):
        raise HTTPException(400, message)


@app.get("/api/accounts")
async def api_accounts():
    return {"accounts": store.all()}


@app.post("/api/accounts")
async def api_add_account(body: AccountIn):
    _require_some_text(body, tuple(f for f in FIELDS if f != "doc"), "Fill in at least one field besides DOC.")
    row = store.add(body)
    await hub.changed()
    return row


@app.put("/api/accounts/{row_id}")
async def api_update_account(row_id: str, body: AccountIn):
    _require_some_text(body, tuple(f for f in FIELDS if f != "doc"), "Fill in at least one field besides DOC.")
    row = store.update(row_id, body)
    if row is None:
        raise HTTPException(404, "No such row.")
    await hub.changed()
    return row


@app.patch("/api/accounts/{row_id}/status")
async def api_set_status(row_id: str, body: StatusIn):
    row = store.set(row_id, active=body.active)
    if row is None:
        raise HTTPException(404, "No such row.")
    await hub.changed()
    return row


@app.patch("/api/accounts/{row_id}/job_status")
async def api_set_job_status(row_id: str, body: JobStatusIn):
    row = store.set(row_id, job_status=body.job_status)
    if row is None:
        raise HTTPException(404, "No such row.")
    await hub.changed()
    return row


@app.delete("/api/accounts/{row_id}")
async def api_delete_account(row_id: str):
    if not store.delete(row_id):
        raise HTTPException(404, "No such row.")
    # Clients managed through this GV account lose the link (their manager name stays).
    for client in clients.all():
        if client["manager_gv"] == row_id:
            clients.set(client["id"], manager_gv="")
    for candidate in candidates.all():
        ids = candidate["gv"].split(",")
        if row_id in ids:
            candidates.set(candidate["id"], gv=_gv_ids([i for i in ids if i != row_id]))
    await hub.changed()
    return {"ok": True}


# ---- Client API -------------------------------------------------------------------
def _check_gv(account_id: str) -> None:
    if account_id and not any(a["id"] == account_id for a in store.all()):
        raise HTTPException(400, "That GV account no longer exists. Pick another one.")


def _check_manager_gv(body: ClientIn) -> None:
    _check_gv(body.manager_gv)


@app.get("/api/clients")
async def api_clients():
    return {"clients": clients.all()}


@app.post("/api/clients")
async def api_add_client(body: ClientIn):
    _require_some_text(body, CLIENT_TEXT_FIELDS, "Fill in at least one field.")
    _check_manager_gv(body)
    row = clients.add(body)
    await hub.changed()
    return row


@app.put("/api/clients/{row_id}")
async def api_update_client(row_id: str, body: ClientIn):
    _require_some_text(body, CLIENT_TEXT_FIELDS, "Fill in at least one field.")
    _check_manager_gv(body)
    row = clients.update(row_id, body)
    if row is None:
        raise HTTPException(404, "No such client.")
    await hub.changed()
    return row


@app.patch("/api/clients/{row_id}/status")
async def api_set_client_status(row_id: str, body: ClientStatusIn):
    row = clients.set(row_id, status=body.status)
    if row is None:
        raise HTTPException(404, "No such client.")
    await hub.changed()
    return row


@app.delete("/api/clients/{row_id}")
async def api_delete_client(row_id: str):
    if not clients.delete(row_id):
        raise HTTPException(404, "No such client.")
    await hub.changed()
    return {"ok": True}


# ---- Candidate API ----------------------------------------------------------------
@app.get("/api/candidates")
async def api_candidates():
    return {"candidates": candidates.all()}


def _check_candidate(body: CandidateIn) -> None:
    if not (body.gv or body.phone.strip()):
        raise HTTPException(400, "Pick a GV account or enter a phone number.")
    for account_id in body.gv.split(","):
        _check_gv(account_id)


def _same_phone(phone: str, skip_id: str = "") -> dict | None:
    """The candidate that already has this phone number (one row per number), if any."""
    key = phone_key(phone)
    if not key:
        return None
    return next((r for r in candidates.all() if r["id"] != skip_id and phone_key(r["phone"]) == key), None)


@app.post("/api/candidates")
async def api_add_candidate(body: CandidateIn):
    _check_candidate(body)
    existing = _same_phone(body.phone)
    if existing:
        # Same number already listed: add this GV account and these channels to that row.
        row = candidates.set(
            existing["id"],
            gv=_gv_ids(existing["gv"].split(",") + body.gv.split(",")),
            channels=_channels(existing["channels"].split(",") + body.channels.split(",")),
            availability=existing["availability"] if existing["availability"] != "unknown" else body.availability,
        )
        await hub.changed()
        return {**row, "merged": True}
    row = candidates.add(body)
    await hub.changed()
    return row


@app.put("/api/candidates/{row_id}")
async def api_update_candidate(row_id: str, body: CandidateIn):
    _check_candidate(body)
    if _same_phone(body.phone, skip_id=row_id):
        raise HTTPException(400, "Another candidate already has this phone number. Edit that row instead.")
    row = candidates.update(row_id, body)
    if row is None:
        raise HTTPException(404, "No such candidate.")
    await hub.changed()
    return row


@app.patch("/api/candidates/{row_id}/channels")
async def api_set_channels(row_id: str, body: ChannelsIn):
    row = candidates.set(row_id, channels=body.channels)
    if row is None:
        raise HTTPException(404, "No such candidate.")
    await hub.changed()
    return row


@app.patch("/api/candidates/{row_id}/availability")
async def api_set_availability(row_id: str, body: AvailabilityIn):
    row = candidates.set(row_id, availability=body.availability)
    if row is None:
        raise HTTPException(404, "No such candidate.")
    await hub.changed()
    return row


@app.delete("/api/candidates/{row_id}")
async def api_delete_candidate(row_id: str):
    if not candidates.delete(row_id):
        raise HTTPException(404, "No such candidate.")
    await hub.changed()
    return {"ok": True}


@app.websocket("/ws")
async def live_updates(websocket: WebSocket):
    # Login is checked inside (the HTTP login middleware does not see WebSocket connections).
    await hub.serve(websocket)
