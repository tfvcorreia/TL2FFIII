from fastapi import FastAPI, Depends, HTTPException, Query, Request, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Dict, List, Optional
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from collections import Counter
from functools import lru_cache
import csv
import logging
import json
import threading
import requests

from app import login
from app.database import BACKUPS_KEPT, SessionLocal, back_up_daily, daily_backups, get_db, init_db
from app.models import ImportedTransaction, Provider, SyncState, SyncLog, Settings
from app.services.truelayer import TrueLayerService
from app.services.categories import (
    PAYMENT_TYPES, category_suggester, own_category, read_past_spending, single_withdrawal,
)
from app.services.firefly import FireflyService
from app.services.transfers import days_apart, pair_key, suggest_transfers
from app.config import settings
from app.secret_store import SECRET_SETTINGS, decrypt, encrypt, secrets_problem

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastAPI
app = FastAPI(title="TrueLayer to Firefly III Integration")


def from_another_site(request: Request) -> bool:
    """Whether a browser sent this request from a page of another website"""
    # Browsers send Sec-Fetch-Site only over HTTPS or to localhost, but always send Origin with a change.
    # Neither header means the request is not from a browser page, such as one from curl.
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site != "same-origin"
    origin = request.headers.get("origin")
    return origin is not None and urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Open only the login page, its styles and the health check to browsers that have not logged in"""
    path = request.scope["path"]
    if path in ("/login", "/health") or path.startswith("/static/"):
        return await call_next(request)
    if login.session_is_valid(request.cookies.get(login.COOKIE, "")):
        response = await call_next(request)
    elif path.startswith("/api/"):
        response = JSONResponse({"detail": "Log in first."}, 401)
    else:
        response = RedirectResponse("/login", 303)
    # Stops the Back button from showing pages after logging out
    response.headers["Cache-Control"] = "no-store"
    return response


# Added after require_login, so it runs first
@app.middleware("http")
async def block_other_sites(request: Request, call_next):
    """Refuse changes sent by other websites, and keep them from showing this app inside their pages"""
    if request.method not in ("GET", "HEAD", "OPTIONS") and from_another_site(request):
        logger.warning("Blocked a %s to %s from another website", request.method, request.url.path)
        return JSONResponse({"detail": "This request came from another website, so it was blocked."}, 403)
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    return response


# Setup templates
templates = Jinja2Templates(directory="app/templates")

# Setup styles and scripts; the version makes browsers fetch them again after an update
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates.env.globals["asset_version"] = int(max(f.stat().st_mtime for f in Path("app/static").iterdir()))

# Initialize services
truelayer_service = TrueLayerService()
firefly_service = FireflyService()

# Background scheduler for automatic syncs
scheduler = BackgroundScheduler()

# Held while syncing, so scheduled and manual syncs never overlap
sync_lock = threading.Lock()


# ============================================================================
# SETTINGS HELPER FUNCTIONS
# ============================================================================

def get_setting(db: Session, key: str, default=None):
    """Get a setting from database"""
    setting = db.query(Settings).filter(Settings.key == key).first()
    if setting:
        value = decrypt(setting.value) if key in SECRET_SETTINGS else setting.value
        try:
            return json.loads(value) if value else default
        except:
            return value
    return default

def set_setting(db: Session, key: str, value):
    """Save a setting to database"""
    setting = db.query(Settings).filter(Settings.key == key).first()
    if not setting:
        setting = Settings(key=key)
        db.add(setting)
    
    if not isinstance(value, str):
        value = json.dumps(value)
    
    setting.value = encrypt(value) if key in SECRET_SETTINGS else value
    setting.updated_at = datetime.utcnow()
    db.commit()


# ============================================================================
# BACKGROUND SYNC FUNCTION
# ============================================================================

def sync_provider_to_firefly(db: Session, provider: Provider) -> Dict:
    """Fetch each account once and import that same batch to Firefly III."""
    def import_account(account_id: str, account_name: str, transactions: List[Dict]) -> Dict:
        return firefly_service.sync_truelayer_transactions(
            transactions,
            account_name,
            provider.name,
            account_id,
            db,
        )

    return truelayer_service.sync_provider(db, provider, import_account)


def sync_and_log(db: Session, provider: Provider) -> Dict:
    """Sync one provider and record the outcome. The caller must hold sync_lock."""
    provider_name = provider.name
    try:
        result = sync_provider_to_firefly(db, provider)
    except Exception as e:
        logger.error(f"Error syncing provider {provider_name}: {str(e)}")
        db.rollback()
        summary = getattr(e, "summary", {})
        db.add(SyncLog(
            provider_name=provider_name,
            status="partial" if summary.get("accounts_processed") else "error",
            transactions_synced=summary.get("transactions_synced", 0),
            error_message=str(e),
            details=summary
        ))
        db.commit()
        raise

    logger.info(
        "Synced %s new transactions for provider %s",
        result["transactions_synced"],
        provider_name,
    )
    db.add(SyncLog(
        provider_name=provider_name,
        status="success",
        transactions_synced=result["transactions_synced"],
        details=result
    ))
    db.commit()
    return result


def send_alert(address: str, message: str) -> Optional[str]:
    """Send a message to an ntfy topic. Returns what went wrong, or None if it was sent.
    The address is left out of errors, because anyone who knows it can read the alerts."""
    try:
        # Following a redirect would turn this into a GET, which succeeds without sending anything
        response = requests.post(
            address, data=message.encode(), headers={"Title": "TL2FFIII"}, timeout=10, allow_redirects=False,
        )
    except requests.RequestException as e:
        return f"Could not reach the alert address ({type(e).__name__})"
    if response.is_redirect:
        return "The alert address redirects elsewhere. Check http:// or https://"
    return None if response.ok else f"The alert address answered HTTP {response.status_code}"


def alert_new_problems(db: Session):
    """Send one alert for each bank that starts failing and each account that goes quiet.
    A problem is sent again only if it ends and comes back. Alerts must never stop a sync."""
    try:
        address = get_setting(db, "alert_address")
        if not address:
            return
        activity = account_activity(db)
        quiet = {s.account_id: s.provider_name for s in db.query(SyncState) if activity.get(s.account_id, {}).get("quiet")}
        now = {"failing": failing_providers(db, db.query(Provider).all()), "quiet": sorted(quiet)}
        sent = get_setting(db, "alerts_sent", {"failing": [], "quiet": []})

        # Only the names given to the banks in this app: no account names, amounts or error details
        lines = [f"{name} did not fully sync." for name in now["failing"] if name not in sent["failing"]]
        newly_quiet = Counter(bank for account, bank in quiet.items() if account not in sent["quiet"])
        lines += [
            f"{count} account{' has' if count == 1 else 's have'} gone quiet at {bank}."
            for bank, count in newly_quiet.items()
        ]
        if lines:
            problem = send_alert(address, "\n".join([*lines, "Open the dashboard for details."]))
            if problem:
                logger.warning("Alert not sent, trying again after the next sync: %s", problem)
                return
        if now != sent:
            set_setting(db, "alerts_sent", now)
    except Exception:
        logger.exception("Could not check for alerts")


def scheduled_sync() -> Optional[List[str]]:
    """
    Sync all enabled providers
    Returns the error of each failed provider, or None if a sync was already running
    """
    if not sync_lock.acquire(blocking=False):
        logger.warning("Skipping sync: another sync is still running")
        return None

    try:
        logger.info("Starting scheduled sync...")
        failures = []
        db = SessionLocal()
        try:
            for provider in db.query(Provider).filter(Provider.enabled == True).all():
                provider_name = provider.name
                try:
                    sync_and_log(db, provider)
                except Exception as e:
                    failures.append(f"{provider_name}: {e}")
            alert_new_problems(db)
        finally:
            db.close()

        logger.info("Scheduled sync completed")
        return failures
    finally:
        sync_lock.release()


# ============================================================================
# STARTUP / SHUTDOWN
# ============================================================================

@app.on_event("startup")
def startup_event():
    """Initialize database and start scheduler"""
    logger.info("Initializing database...")
    init_db()
    back_up_daily()
    
    # Load persisted settings from the database into the live service objects.
    # Without this, truelayer_service/firefly_service silently reset to blank
    # defaults on every restart, even though the DB and UI still show saved values.
    db = SessionLocal()
    sync_interval = settings.sync_interval_minutes
    try:
        tl_client_id = get_setting(db, "truelayer_client_id")
        tl_client_secret = get_setting(db, "truelayer_client_secret")
        if tl_client_id:
            truelayer_service.client_id = tl_client_id
        if tl_client_secret:
            truelayer_service.client_secret = tl_client_secret

        firefly_url = get_setting(db, "firefly_url")
        firefly_token = get_setting(db, "firefly_token")
        if firefly_url:
            firefly_service.base_url = firefly_url.rstrip('/')
        if firefly_token:
            firefly_service.token = firefly_token
            firefly_service.headers = {
                "Authorization": f"Bearer {firefly_token}",
                "Content-Type": "application/json",
                "Accept": "application/json"
            }
        sync_interval = max(1, int(get_setting(db, "sync_interval", sync_interval)))
        logger.info("Loaded persisted TrueLayer/Firefly settings into live services")
    except Exception as e:
        logger.error(f"Failed to load persisted settings at startup: {e}")
    finally:
        db.close()
    
    # Start background scheduler
    if not scheduler.running:
        # Twice a day, so a restart or a missed run never skips a day's backup
        scheduler.add_job(back_up_daily, trigger=IntervalTrigger(hours=12), id="backup_job", replace_existing=True)
        scheduler.add_job(
            scheduled_sync,
            trigger=IntervalTrigger(minutes=sync_interval),
            id="sync_job",
            replace_existing=True
        )
        scheduler.start()
        logger.info(f"Scheduler started - syncing every {sync_interval} minutes")


@app.on_event("shutdown")
def shutdown_event():
    """Cleanup on shutdown"""
    if scheduler.running:
        scheduler.shutdown()
        logger.info("Scheduler stopped")


# ============================================================================
# WEB UI ROUTES
# ============================================================================

def import_history(db: Session, days: int = 30) -> List[Dict]:
    """New transactions and failed syncs for each of the last days, in UTC"""
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=days - 1 - i) for i in range(days)]
    day = func.date(SyncLog.timestamp)
    totals = {
        str(date): (count or 0, failures)
        for date, count, failures in db.query(
            day,
            func.sum(SyncLog.transactions_synced),
            func.sum(case((SyncLog.status == "success", 0), else_=1)),
        ).filter(SyncLog.timestamp >= datetime.combine(dates[0], datetime.min.time())).group_by(day)
    }
    history = []
    for date in dates:
        count, failures = totals.get(str(date), (0, 0))
        history.append({"date": date, "count": count, "failures": failures})
    return history


def failing_providers(db: Session, providers: List[Provider]) -> List[str]:
    """Names of enabled providers whose latest sync did not fully succeed"""
    failing = []
    for provider in providers:
        latest = db.query(SyncLog).filter(SyncLog.provider_name == provider.name).order_by(
            SyncLog.timestamp.desc()
        ).first()
        if provider.enabled and latest and latest.status != "success":
            failing.append(provider.name)
    return failing


def account_activity(db: Session, today: Optional[date] = None) -> Dict[str, Dict]:
    """Newest transaction of each account, and whether it has been quiet for unusually long.
    Accounts of paused or deleted providers are never quiet."""
    today = today or datetime.utcnow().date()
    active = {name for name, in db.query(Provider.name).filter(Provider.enabled == True)}
    day = func.substr(ImportedTransaction.transaction_details["date"].as_string(), 1, 10)
    days = {}
    for account_id, value in db.query(ImportedTransaction.account_id, day).filter(day.isnot(None)).distinct():
        days.setdefault(account_id, set()).add(date.fromisoformat(value))

    activity = {}
    for state in db.query(SyncState):
        seen = days.get(state.account_id, set())
        if state.last_sync_timestamp:
            seen.add(date.fromisoformat(state.last_sync_timestamp[:10]))
        if not seen:
            continue
        ordered = sorted(seen)
        gaps = [(later - earlier).days for earlier, later in zip(ordered, ordered[1:])]
        # Twice the longest usual gap suits both daily spending and monthly savings.
        # 45 days still allows for a monthly payment that arrives late.
        limit = min(45, max(7, 2 * max(gaps))) if len(gaps) >= 3 else 45
        silent = (today - ordered[-1]).days
        activity[state.account_id] = {
            "last": ordered[-1],
            "days": silent,
            "limit": limit,
            "quiet": state.provider_name in active and silent > limit,
        }
    return activity


def login_page(request: Request, wrong: bool = False):
    return templates.TemplateResponse(request, "login.html", {
        "password_is_set": login.password_is_set(),
        "min_length": login.MIN_PASSWORD_LENGTH,
        "wrong": wrong,
    }, status_code=401 if wrong else 200)


@app.get("/login", response_class=HTMLResponse)
def show_login(request: Request):
    return login_page(request)


@app.post("/login", response_class=HTMLResponse)
async def log_in(request: Request, password: str = Form("")):
    if not await login.password_matches(password):
        return login_page(request, wrong=True)
    response = RedirectResponse("/", 303)
    response.set_cookie(
        login.COOKIE, login.new_session(), max_age=login.SESSION_SECONDS, httponly=True, samesite="lax",
        # Behind an HTTPS proxy the app itself sees plain HTTP, so go by the address the browser reports
        secure=request.headers.get("origin", "").startswith("https://"),
    )
    return response


@app.post("/logout")
def log_out():
    response = RedirectResponse("/login", 303)
    response.delete_cookie(login.COOKIE)
    return response


@app.get("/", response_class=HTMLResponse)
def index(request: Request, db: Session = Depends(get_db)):
    """Main dashboard"""
    providers = db.query(Provider).all()
    sync_states = db.query(SyncState).all()
    recent_logs = db.query(SyncLog).order_by(SyncLog.timestamp.desc()).limit(10).all()
    
    # Test Firefly connection
    firefly_connected = firefly_service.test_connection()
    
    history = import_history(db)
    activity = account_activity(db)
    job = scheduler.get_job("sync_job")
    
    return templates.TemplateResponse(request, "dashboard.html", {
        "page": "dashboard",
        "timezone": get_setting(db, "timezone", settings.timezone),
        "providers": providers,
        "sync_states": sync_states,
        "recent_logs": recent_logs,
        "firefly_connected": firefly_connected,
        "secrets_problem": secrets_problem(db),
        "failing": failing_providers(db, providers),
        "activity": activity,
        "quiet": [state for state in sync_states if activity.get(state.account_id, {}).get("quiet")],
        "unresolved_count": db.query(ImportedTransaction).filter_by(status="processing").count(),
        "history": history,
        "history_max": max(day["count"] for day in history) or 1,
        "next_sync": job.next_run_time.astimezone(timezone.utc).replace(tzinfo=None) if job else None,
    })

SENT_PER_PAGE = 50


@app.get("/sent", response_class=HTMLResponse)
def sent_page(
    request: Request,
    account: str = "",
    result: str = "",
    page: int = Query(1, ge=1, le=100000),
    db: Session = Depends(get_db),
):
    """Every transaction sent to Firefly III, newest first"""
    sync_states = db.query(SyncState).order_by(SyncState.account_name).all()
    records = db.query(ImportedTransaction)
    if account:
        records = records.filter_by(account_id=account)
    if result == "processing":
        records = records.filter_by(status="processing")
    elif result:
        records = records.filter_by(status="imported", outcome=result)
    total = records.count()
    return templates.TemplateResponse(request, "sent.html", {
        "page": "sent",
        "timezone": get_setting(db, "timezone", settings.timezone),
        "records": records.order_by(ImportedTransaction.created_at.desc(), ImportedTransaction.id.desc())
            .offset((page - 1) * SENT_PER_PAGE).limit(SENT_PER_PAGE).all(),
        "total": total,
        "number": page,
        "pages": max(1, -(-total // SENT_PER_PAGE)),
        "account": account,
        "result": result,
        "sync_states": sync_states,
        "account_names": {state.account_id: state.account_name for state in sync_states},
    })


# shortcut: only recent transactions are compared, until someone needs to look further back
TRANSFER_DAYS = 90

# How far back to look for payments without a category
CATEGORY_DAYS = 90


@app.get("/transfers", response_class=HTMLResponse)
def transfers_page(request: Request, db: Session = Depends(get_db)):
    """Withdrawals and deposits that look like two sides of one transfer"""
    dismissed = get_setting(db, "dismissed_transfers", [])
    today = datetime.utcnow().date()
    period = (today - timedelta(days=TRANSFER_DAYS), today + timedelta(days=1))
    try:
        pairs = suggest_transfers(
            firefly_service.list_transactions("withdrawal", *period),
            firefly_service.list_transactions("deposit", *period),
            dismissed,
        )
    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("Could not read transactions from Firefly III: %s", e)
        pairs = None
    return templates.TemplateResponse(request, "transfers.html", {
        "page": "transfers",
        "timezone": get_setting(db, "timezone", settings.timezone),
        "pairs": pairs,
        "days": TRANSFER_DAYS,
        "dismissed_count": len(dismissed),
    })


def chosen_categories(groups: List[Dict]) -> List[tuple]:
    """(description, category) of each withdrawal with a category, oldest first"""
    splits = [split for split in map(single_withdrawal, groups) if split and own_category(split)]
    return [(s["description"], own_category(s)) for s in sorted(splits, key=lambda s: s["date"])]


@lru_cache(maxsize=1)
def earlier_categories(firefly_url: str, until: date) -> List[tuple]:
    """Two years of chosen categories before a date. Kept for the day, because reading them is slow."""
    return chosen_categories(firefly_service.list_transactions("withdrawal", until - timedelta(days=730), until))


@app.get("/categories", response_class=HTMLResponse)
def categories_page(request: Request, db: Session = Depends(get_db)):
    """Withdrawals without a category, with a suggestion for each"""
    today = datetime.utcnow().date()
    start = today - timedelta(days=CATEGORY_DAYS)
    past = get_setting(db, "past_spending", [])
    rows, categories = None, []
    try:
        categories = sorted(set(firefly_service.list_names("categories")) - PAYMENT_TYPES, key=str.lower)
        groups = firefly_service.list_transactions("withdrawal", start, today + timedelta(days=1))
        history = earlier_categories(firefly_service.base_url, start - timedelta(days=1)) + chosen_categories(groups)
        suggest = category_suggester(history, past, categories)
        rows = [
            {"id": group["id"], "paid": split, "suggestion": suggest(split["description"])}
            for group in groups
            if (split := single_withdrawal(group)) and not own_category(split)
        ]
        rows.sort(key=lambda row: row["paid"]["date"], reverse=True)
    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("Could not read categories from Firefly III: %s", e)
    return templates.TemplateResponse(request, "categories.html", {
        "page": "categories",
        "timezone": get_setting(db, "timezone", settings.timezone),
        "rows": rows,
        "categories": categories,
        "days": CATEGORY_DAYS,
        "past_merchants": len(past),
    })


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db)):
    """Settings page"""
    backups = daily_backups()
    return templates.TemplateResponse(request, "settings.html", {
        "latest_backup": backups[-1].stem[-10:] if backups else None,
        "backups_kept": BACKUPS_KEPT,
        "page": "settings",
        "timezone": get_setting(db, "timezone", settings.timezone),
    })

# ============================================================================
# API ROUTES - PROVIDERS
# ============================================================================

@app.post("/api/providers")
async def create_provider(
    name: str = Form(...),
    provider_type: str = Form(...),
    access_token: str = Form(...),
    refresh_token: str = Form(...),
    db: Session = Depends(get_db)
):
    """Add a new provider"""
    # Check if provider already exists
    existing = db.query(Provider).filter(Provider.name == name).first()
    if existing:
        raise HTTPException(400, "Provider with this name already exists")
    
    provider = Provider(
        name=name,
        provider_type=provider_type,
        access_token=access_token,
        refresh_token=refresh_token
    )
    
    db.add(provider)
    db.commit()
    db.refresh(provider)
    
    return {"status": "success", "provider": {
        "id": provider.id,
        "name": provider.name,
        "type": provider.provider_type
    }}


@app.get("/api/providers")
async def list_providers(db: Session = Depends(get_db)):
    """List all providers"""
    providers = db.query(Provider).all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "type": p.provider_type,
            "enabled": p.enabled,
            "created_at": p.created_at.isoformat()
        }
        for p in providers
    ]


@app.delete("/api/providers/{provider_id}")
async def delete_provider(provider_id: int, db: Session = Depends(get_db)):
    """Delete a provider"""
    provider = db.query(Provider).filter(Provider.id == provider_id).first()
    if not provider:
        raise HTTPException(404, "Provider not found")
    
    db.delete(provider)
    db.commit()
    
    return {"status": "success"}


@app.put("/api/providers/{provider_id}/toggle")
async def toggle_provider(provider_id: int, db: Session = Depends(get_db)):
    """Enable/disable a provider"""
    provider = db.query(Provider).filter(Provider.id == provider_id).first()
    if not provider:
        raise HTTPException(404, "Provider not found")
    
    provider.enabled = not provider.enabled
    db.commit()
    
    return {"status": "success", "enabled": provider.enabled}


@app.get("/api/imported-transactions/unresolved")
def list_unresolved_transactions(db: Session = Depends(get_db)):
    """List imports requiring manual reconciliation."""
    records = db.query(ImportedTransaction).filter_by(status="processing").order_by(
        ImportedTransaction.created_at
    ).all()
    return [
        {
            "id": record.id,
            "provider_name": record.provider_name,
            "account_id": record.account_id,
            "external_id": record.external_id,
            "transaction_details": record.transaction_details,
            "error_message": record.error_message,
            "created_at": record.created_at.isoformat() if record.created_at else None,
        }
        for record in records
    ]


def get_unresolved_transaction(import_id: int, db: Session) -> ImportedTransaction:
    record = db.query(ImportedTransaction).filter_by(id=import_id).first()
    if not record:
        raise HTTPException(404, "Unresolved import not found")
    if record.status != "processing":
        raise HTTPException(409, "Import is no longer unresolved")
    return record


def comparable(transaction: Dict, own_account: Optional[str] = None) -> Dict[str, str]:
    """The fields of a sent or stored transaction, written the same way for both"""
    amount = transaction.get("amount")
    return {
        "Type": (transaction.get("type") or "").capitalize(),
        "Date": (transaction.get("date") or "")[:10],
        "Amount": f"{Decimal(str(amount)):.2f} {transaction.get('currency_code') or ''}".strip() if amount else "",
        "Description": transaction.get("description") or "",
        "From": transaction.get("source_name") or (own_account if transaction.get("type") == "withdrawal" else "") or "",
        "To": transaction.get("destination_name") or (own_account if transaction.get("type") == "deposit" else "") or "",
        "Category": transaction.get("category_name") or "",
        "Budget": transaction.get("budget_name") or "",
        "Tags": ", ".join(transaction.get("tags") or []),
        "Notes": transaction.get("notes") or "",
    }


@app.get("/api/imported-transactions/{import_id}/compare")
def compare_with_firefly(import_id: int, db: Session = Depends(get_db)):
    """What was sent for one transaction beside what Firefly III holds now"""
    record = db.query(ImportedTransaction).filter_by(id=import_id).first()
    if not record:
        raise HTTPException(404, "Import not found")
    try:
        if record.firefly_transaction_id:
            group = firefly_service.get_transaction(record.firefly_transaction_id)
        else:
            group = firefly_service.find_transaction(record.external_id, record.firefly_account_id)
    except (requests.RequestException, KeyError, ValueError) as e:
        logger.warning("Could not read transaction %s from Firefly III: %s", record.external_id, e)
        raise HTTPException(502, "Firefly III did not give a usable answer. Try again.")

    stored = None
    if group:
        splits = group["attributes"]["transactions"]
        stored = next((s for s in splits if s.get("external_id") == record.external_id), splits[0])
    state = db.query(SyncState).filter_by(account_id=record.account_id).first()
    sent = comparable(record.transaction_details, state and state.account_name) if record.transaction_details else {}
    now = comparable(stored) if stored else {}
    return {
        "in_firefly": bool(stored),
        "sent_saved": bool(sent),
        "outcome": record.outcome,
        "fields": [
            {"name": name, "sent": sent.get(name, ""), "stored": now.get(name, "")}
            for name in comparable({})
            if sent.get(name) or now.get(name)
        ],
    }


@app.post("/api/imported-transactions/{import_id}/mark-imported")
def mark_imported_transaction(import_id: int, db: Session = Depends(get_db)):
    """Record that an unresolved transaction was verified in Firefly III."""
    record = get_unresolved_transaction(import_id, db)
    record.status = "imported"
    record.outcome = "marked"
    db.commit()
    return {"status": "imported", "id": import_id}


@app.delete("/api/imported-transactions/{import_id}")
def release_unresolved_transaction(import_id: int, db: Session = Depends(get_db)):
    """Allow a later sync to retry an unresolved transaction."""
    record = get_unresolved_transaction(import_id, db)
    db.delete(record)
    db.commit()
    return {"status": "retry_allowed", "id": import_id}


class TransferPair(BaseModel):
    withdrawal_id: str
    deposit_id: str


@app.post("/api/transfers")
def join_transfer(pair: TransferPair, db: Session = Depends(get_db)):
    """Turn the withdrawal into a transfer, then delete the deposit that repeats it"""
    if not sync_lock.acquire(blocking=False):
        raise HTTPException(409, "A sync or another change is running. Try again in a moment.")
    try:
        try:
            withdrawal = firefly_service.get_transaction(pair.withdrawal_id)
            deposit = firefly_service.get_transaction(pair.deposit_id)
            if not withdrawal or not deposit or days_apart(withdrawal, deposit) is None:
                raise HTTPException(409, "One side has changed in Firefly III. Reload the page.")
            received = deposit["attributes"]["transactions"][0]
            changed = firefly_service.make_transfer(withdrawal, received["destination_id"])
        except (requests.RequestException, KeyError, TypeError, ValueError) as e:
            logger.warning("Could not make transfer %s: %s", pair.withdrawal_id, e)
            raise HTTPException(
                502, f"Firefly III did not confirm the change. Check transaction {pair.withdrawal_id} there. "
                "Nothing was deleted."
            )
        if not changed:
            raise HTTPException(502, "Firefly III did not make the transfer. Nothing was deleted.")

        try:
            firefly_service.delete_transaction(pair.deposit_id)
        except requests.RequestException as e:
            logger.warning("Could not delete transaction %s: %s", pair.deposit_id, e)
            raise HTTPException(
                502, f"The transfer was made, but transaction {pair.deposit_id} may still be there, "
                "which counts the money twice. Delete it in Firefly III."
            )

        # Keeps the deposit's own record, so a later sync does not send it again
        if received.get("external_id"):
            db.query(ImportedTransaction).filter_by(external_id=received["external_id"]).update({
                "status": "imported", "outcome": "joined", "firefly_transaction_id": pair.withdrawal_id,
            })
            db.commit()
        return {"status": "success"}
    finally:
        sync_lock.release()


@app.post("/api/transfers/dismiss")
def dismiss_transfer(pair: TransferPair, db: Session = Depends(get_db)):
    """Stop suggesting this pair"""
    dismissed = get_setting(db, "dismissed_transfers", [])
    key = pair_key(pair.withdrawal_id, pair.deposit_id)
    if key not in dismissed:
        set_setting(db, "dismissed_transfers", [*dismissed, key])
    return {"status": "success"}


@app.delete("/api/transfers/dismissed")
def restore_dismissed_transfers(db: Session = Depends(get_db)):
    """Suggest every dismissed pair again"""
    set_setting(db, "dismissed_transfers", [])
    return {"status": "success"}


class CategoryChoice(BaseModel):
    transaction_id: int
    category: str


@app.post("/api/categories")
def save_category(choice: CategoryChoice):
    """Set the category of a withdrawal that has none, and the budget with the same name if there is one"""
    try:
        group = firefly_service.get_transaction(str(choice.transaction_id))
        split = group and single_withdrawal(group)
        if not split or own_category(split):
            raise HTTPException(409, "This payment has changed in Firefly III. Reload the page.")
        if choice.category in PAYMENT_TYPES or choice.category not in firefly_service.list_names("categories"):
            raise HTTPException(422, "Choose a category that exists in Firefly III.")
        budget = None
        if not split.get("budget_name"):
            budget = next((
                name for name in firefly_service.list_names("budgets") if name.lower() == choice.category.lower()
            ), None)
        saved = firefly_service.set_category(group, choice.category, budget)
    except (requests.RequestException, KeyError, TypeError, ValueError) as e:
        logger.warning("Could not set the category of transaction %s: %s", choice.transaction_id, e)
        saved = False
    if not saved:
        raise HTTPException(
            502, f"Firefly III did not confirm the change. Check transaction {choice.transaction_id} there."
        )
    return {"status": "success", "budget": budget}


class PastSpending(BaseModel):
    csv: str = Field(max_length=5_000_000)


@app.post("/api/categories/past")
def import_past_spending(past: PastSpending, db: Session = Depends(get_db)):
    """Replace the past spending that suggestions learn from"""
    try:
        merchants = read_past_spending(past.csv)
    except (ValueError, csv.Error) as e:
        raise HTTPException(422, f"Could not read the file. {e}")
    set_setting(db, "past_spending", merchants)
    return {"status": "success", "merchants": len(merchants)}


@app.put("/api/providers/{provider_id}/reauth")
def reauthenticate_provider(
    provider_id: int,
    refresh_token: str = Form(...),
    db: Session = Depends(get_db)
):
    """Re-insert a fresh refresh token for a provider, and use it immediately
    to obtain a matching access token so the stored pair is always consistent."""
    provider = db.query(Provider).filter(Provider.id == provider_id).first()
    if not provider:
        raise HTTPException(404, "Provider not found")

    try:
        access_token, new_refresh_token, expires_at = truelayer_service.refresh_access_token(
            refresh_token
        )
    except Exception as e:
        logger.error(f"Re-authentication failed for {provider.name}: {e}")
        raise HTTPException(400, f"Could not validate refresh token: {e}")

    provider.access_token = access_token
    provider.refresh_token = new_refresh_token
    provider.token_expires_at = expires_at
    provider.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(provider)

    logger.info(f"Re-authenticated provider: {provider.name}")

    return {"status": "success", "message": "Provider re-authenticated successfully"}


# ============================================================================
# API ROUTES - SYNC
# ============================================================================

@app.post("/api/sync")
def manual_sync():
    """Manually trigger a sync"""
    failures = scheduled_sync()
    if failures is None:
        raise HTTPException(409, "A sync is already running")
    if failures:
        raise HTTPException(500, " ".join(failures))
    return {"status": "success", "message": "Sync completed"}


@app.post("/api/sync/{provider_id}")
def sync_provider(provider_id: int, db: Session = Depends(get_db)):
    """Sync a specific provider"""
    provider = db.query(Provider).filter(Provider.id == provider_id).first()
    if not provider:
        raise HTTPException(404, "Provider not found")
    if not sync_lock.acquire(blocking=False):
        raise HTTPException(409, "A sync is already running")

    try:
        return {"status": "success", "result": sync_and_log(db, provider)}
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        sync_lock.release()


@app.get("/api/sync/status")
async def sync_status(db: Session = Depends(get_db)):
    """Get current sync status"""
    total_providers = db.query(Provider).count()
    enabled_providers = db.query(Provider).filter(Provider.enabled == True).count()
    total_accounts = db.query(SyncState).count()
    
    last_sync = db.query(SyncLog).order_by(SyncLog.timestamp.desc()).first()
    
    return {
        "total_providers": total_providers,
        "enabled_providers": enabled_providers,
        "total_accounts": total_accounts,
        "last_sync": last_sync.timestamp.isoformat() if last_sync else None,
        "scheduler_running": scheduler.running
    }


# ============================================================================
# API ROUTES - FIREFLY
# ============================================================================

@app.get("/api/firefly/test")
def test_firefly(db: Session = Depends(get_db)):
    """Test Firefly III connection using saved settings"""
    firefly_url = get_setting(db, "firefly_url")
    firefly_token = get_setting(db, "firefly_token")
    
    if not firefly_url or not firefly_token:
        return {"connected": False}
    
    try:
        response = requests.get(
            f"{firefly_url}/api/v1/about",
            headers={
                "Authorization": f"Bearer {firefly_token}",
                "Accept": "application/json"
            },
            timeout=10
        )
        return {"connected": response.status_code == 200}
    except:
        return {"connected": False}


@app.get("/api/firefly/accounts")
def get_firefly_accounts():
    """Get Firefly III accounts"""
    try:
        accounts = firefly_service.get_accounts()
        return {"status": "success", "accounts": accounts}
    except Exception as e:
        raise HTTPException(500, str(e))


# ============================================================================
# API ROUTES - SETTINGS
# ============================================================================

@app.get("/api/settings")
async def get_settings(db: Session = Depends(get_db)):
    """Get current settings"""
    return {
        "firefly_url": get_setting(db, "firefly_url", settings.firefly_url),
        "firefly_token": "configured" if get_setting(db, "firefly_token") else None,
        "truelayer_client_id": get_setting(db, "truelayer_client_id", settings.truelayer_client_id),
        "sync_interval": get_setting(db, "sync_interval", settings.sync_interval_minutes),
        "timezone": get_setting(db, "timezone", settings.timezone),
        "alert_address": get_setting(db, "alert_address"),
    }


def firefly_token_for(db: Session, firefly_url: str, token: str) -> str:
    """The given token, or the saved one if none was given and the address is unchanged.
    The saved token must never go to a new address."""
    if not token and firefly_url == (get_setting(db, "firefly_url") or "").rstrip('/'):
        return get_setting(db, "firefly_token") or ""
    return token


@app.post("/api/settings/test-firefly")
async def test_firefly_settings(request: Request, db: Session = Depends(get_db)):
    """Test Firefly III connection with provided settings"""
    try:
        data = await request.json()
        firefly_url = data.get("firefly_url", "").rstrip('/')
        firefly_token = firefly_token_for(db, firefly_url, data.get("firefly_token", "").strip())
        
        if not firefly_url or not firefly_token:
            return {"success": False, "error": "URL and token are required"}
        
        response = requests.get(
            f"{firefly_url}/api/v1/about",
            headers={
                "Authorization": f"Bearer {firefly_token}",
                "Accept": "application/json"
            },
            timeout=10
        )
        
        if response.status_code == 200:
            return {"success": True, "message": "Connection successful"}
        else:
            return {"success": False, "error": f"HTTP {response.status_code}"}
            
    except requests.exceptions.ConnectionError:
        return {"success": False, "error": "Cannot connect to Firefly III. Check the URL."}
    except requests.exceptions.Timeout:
        return {"success": False, "error": "Connection timed out"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@app.post("/api/settings/firefly")
async def save_firefly_settings(request: Request, db: Session = Depends(get_db)):
    """Save Firefly III configuration"""
    try:
        data = await request.json()
        
        firefly_url = data.get("firefly_url", "").rstrip('/')
        firefly_token = firefly_token_for(db, firefly_url, data.get("firefly_token", "").strip())
        if not firefly_url or not firefly_token:
            raise HTTPException(400, "The address and token are both required")
        
        set_setting(db, "firefly_url", firefly_url)
        set_setting(db, "firefly_token", firefly_token)
        
        # Update the firefly service
        firefly_service.base_url = firefly_url
        firefly_service.token = firefly_token
        firefly_service.headers = {
            "Authorization": f"Bearer {firefly_token}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
        
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to save Firefly settings: {str(e)}")
        raise HTTPException(500, str(e))


@app.post("/api/settings/truelayer")
async def save_truelayer_settings(request: Request, db: Session = Depends(get_db)):
    """Save TrueLayer API configuration"""
    try:
        data = await request.json()
        
        set_setting(db, "truelayer_client_id", data.get("truelayer_client_id"))
        set_setting(db, "truelayer_client_secret", data.get("truelayer_client_secret"))
        
        truelayer_service.client_id = data.get("truelayer_client_id")
        truelayer_service.client_secret = data.get("truelayer_client_secret")
        
        return {"status": "success"}
    except Exception as e:
        logger.error(f"Failed to save TrueLayer settings: {str(e)}")
        raise HTTPException(500, str(e))


class AlertSettings(BaseModel):
    alert_address: str = Field("", max_length=500, pattern=r"^\s*(https?://\S+)?\s*$")


@app.post("/api/settings/alerts")
def save_alert_settings(data: AlertSettings, db: Session = Depends(get_db)):
    """Save where alerts go. An empty address turns them off."""
    set_setting(db, "alert_address", data.alert_address.strip())
    return {"status": "success"}


@app.post("/api/settings/test-alert")
def test_alert(data: AlertSettings):
    """Send a test alert to the given address, without saving it"""
    problem = send_alert(data.alert_address.strip(), "Test alert. Alerts from TL2FFIII will look like this.")
    if problem:
        raise HTTPException(502, problem)
    return {"status": "success"}


@app.post("/api/settings/app")
async def save_app_settings(request: Request, db: Session = Depends(get_db)):
    """Save application settings"""
    try:
        data = await request.json()
        
        if "sync_interval" in data:
            interval = int(data["sync_interval"])
            if interval < 1:
                raise HTTPException(400, "Sync interval must be at least 1 minute")
            set_setting(db, "sync_interval", interval)
            
            if scheduler.running:
                scheduler.remove_job("sync_job")
                scheduler.add_job(
                    scheduled_sync,
                    trigger=IntervalTrigger(minutes=interval),
                    id="sync_job",
                    replace_existing=True
                )
        
        if "timezone" in data:
            set_setting(db, "timezone", data["timezone"])
        
        return {"status": "success"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to save app settings: {str(e)}")
        raise HTTPException(500, str(e))


# ============================================================================
# HEALTH CHECK
# ============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat()
    }
