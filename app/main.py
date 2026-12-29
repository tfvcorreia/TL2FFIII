from fastapi import FastAPI, Depends, HTTPException, Request, Form
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func
from sqlalchemy.orm import Session
from typing import Dict, List, Optional
from datetime import datetime, timedelta, timezone
from pathlib import Path
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
import logging
import json
import threading
import requests

from app.database import get_db, init_db, SessionLocal
from app.models import ImportedTransaction, Provider, SyncState, SyncLog, Settings
from app.services.truelayer import TrueLayerService
from app.services.firefly import FireflyService
from app.config import settings

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize FastAPI
app = FastAPI(title="TrueLayer to Firefly III Integration")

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
        try:
            return json.loads(setting.value) if setting.value else default
        except:
            return setting.value
    return default

def set_setting(db: Session, key: str, value):
    """Save a setting to database"""
    setting = db.query(Settings).filter(Settings.key == key).first()
    if not setting:
        setting = Settings(key=key)
        db.add(setting)
    
    if not isinstance(value, str):
        value = json.dumps(value)
    
    setting.value = value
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


@app.get("/", response_class=HTMLResponse)
def index(request: Request, db: Session = Depends(get_db)):
    """Main dashboard"""
    providers = db.query(Provider).all()
    sync_states = db.query(SyncState).all()
    recent_logs = db.query(SyncLog).order_by(SyncLog.timestamp.desc()).limit(10).all()
    
    # Test Firefly connection
    firefly_connected = firefly_service.test_connection()
    
    history = import_history(db)
    job = scheduler.get_job("sync_job")
    
    return templates.TemplateResponse(request, "dashboard.html", {
        "page": "dashboard",
        "timezone": get_setting(db, "timezone", settings.timezone),
        "providers": providers,
        "sync_states": sync_states,
        "recent_logs": recent_logs,
        "firefly_connected": firefly_connected,
        "failing": failing_providers(db, providers),
        "unresolved_count": db.query(ImportedTransaction).filter_by(status="processing").count(),
        "history": history,
        "history_max": max(day["count"] for day in history) or 1,
        "next_sync": job.next_run_time.astimezone(timezone.utc).replace(tzinfo=None) if job else None,
    })

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: Session = Depends(get_db)):
    """Settings page"""
    return templates.TemplateResponse(request, "settings.html", {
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


@app.post("/api/imported-transactions/{import_id}/mark-imported")
def mark_imported_transaction(import_id: int, db: Session = Depends(get_db)):
    """Record that an unresolved transaction was verified in Firefly III."""
    record = get_unresolved_transaction(import_id, db)
    record.status = "imported"
    db.commit()
    return {"status": "imported", "id": import_id}


@app.delete("/api/imported-transactions/{import_id}")
def release_unresolved_transaction(import_id: int, db: Session = Depends(get_db)):
    """Allow a later sync to retry an unresolved transaction."""
    record = get_unresolved_transaction(import_id, db)
    db.delete(record)
    db.commit()
    return {"status": "retry_allowed", "id": import_id}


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
        "timezone": get_setting(db, "timezone", settings.timezone)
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
