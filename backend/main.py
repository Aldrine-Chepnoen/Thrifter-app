# This is the main application file for the Thrifter backend API. It sets up the FastAPI application, configures database connections, defines API endpoints for user authentication, item management, and search functionality. The application uses SQLAlchemy for database interactions, Cloudinary for image storage, and a custom search engine for generating image embeddings and performing similarity searches. The code also includes structured logging, error handling, and rate limiting to ensure a robust and secure API. Additionally, there are utility functions for password hashing, JWT token management, and seeding demo data for testing purposes. 
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, Header, Response, Request, BackgroundTasks
import asyncio
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse
import logging
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session, defer, selectinload
from sqlalchemy import or_, and_, func, case
from sqlalchemy.orm import joinedload
import shutil
import os
import uuid
import io
import math
from typing import List, Optional, Union
import numpy as np
from sklearn.metrics.pairwise import cosine_similarity
import json
import re
import csv
import secrets
import urllib.request
from urllib.parse import quote
import requests
from PIL import Image, ImageDraw
from sqlalchemy import text

from database import get_db, engine, Base, SessionLocal
import models
import schemas
import search_engine
import cache
import payments
import vendor_verify
import vendor_premium
import sms
import push
from phone_utils import format_whatsapp_number

# Tables are managed by Alembic migrations
# models.Base.metadata.create_all(bind=engine)

import cloudinary
import cloudinary.uploader
from cloudinary.utils import cloudinary_url
import storage

from config import settings

# Configure Cloudinary
cloudinary.config(
    cloud_name = settings.CLOUDINARY_CLOUD_NAME,
    api_key = settings.CLOUDINARY_API_KEY,
    api_secret = settings.CLOUDINARY_API_SECRET,
    secure = True
)

app = FastAPI(title="Thrifter API")

from logging_config import setup_logging
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError

# Configure structured logging
logger = setup_logging(level="DEBUG" if settings.DEBUG else "INFO")

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    logger.error(f"Validation error: {exc.errors()}", extra={"path": request.url.path})
    return JSONResponse(
        status_code=422,
        content={"detail": "Validation Error", "errors": str(exc.errors())}
    )

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    logger.warning(f"HTTP exception: {exc.detail}", extra={"status_code": exc.status_code, "path": request.url.path})
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail}
    )

@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_exception_handler(request: Request, exc: SQLAlchemyError):
    logger.error(f"Database error: {str(exc)}", exc_info=True, extra={"path": request.url.path})
    return JSONResponse(
        status_code=500,
        content={"detail": "Database Error", "message": "An unexpected database error occurred."}
    )

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Global error: {str(exc)}", exc_info=True, extra={"path": request.url.path})
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal Server Error", "message": str(exc) if settings.DEBUG else "An unexpected error occurred."}
    )

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

# Initialize rate limiter
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

@app.get("/features")
def get_features(db: Session = Depends(get_db)):
    promo_setting = db.query(models.AppSetting).filter(models.AppSetting.key == "promo_10k_enabled").first()
    return {
        "promo_10k_enabled": promo_setting.value_bool if promo_setting else False,
        "delivery_base_fee_ugx": settings.DELIVERY_BASE_FEE_UGX,
        "delivery_rate_per_km_ugx": settings.DELIVERY_RATE_PER_KM_UGX,
        "delivery_max_radius_km": settings.DELIVERY_MAX_RADIUS_KM,
        "cod_rounding_ugx": settings.COD_ROUNDING_UGX,
        "collection_point_lat": settings.COLLECTION_POINT_LAT,
        "collection_point_lng": settings.COLLECTION_POINT_LNG,
        "reservation_minutes": settings.CHECKOUT_RESERVATION_MINUTES,
    }

# Mount images directory
IMAGES_DIR = "images"
if not os.path.exists(IMAGES_DIR):
    os.makedirs(IMAGES_DIR)
app.mount("/images", StaticFiles(directory=IMAGES_DIR), name="images")

# Global search engine
from search_engine import SearchEngine
search_engine = SearchEngine()

import hashlib
import hmac
import base64
import time
import urllib.request
from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

JWT_SECRET = settings.JWT_SECRET
JWT_EXP_SECONDS = settings.JWT_EXP_SECONDS
SEED_DEMO = settings.SEED_DEMO

def get_or_create_vendor(db: Session, name: str, whatsapp: str, location: Optional[str] = None) -> "models.Vendor":
    vendor = db.query(models.Vendor).filter(models.Vendor.name == name).first()
    if not vendor:
        # Only validate when we're about to persist a new vendor's number —
        # an existing vendor being looked up by name (elif below) never
        # writes `whatsapp` at all, so an unrelated/irrelevant value passed
        # in for that case must not block the request.
        formatted_whatsapp = format_whatsapp_number(whatsapp or "")
        if not formatted_whatsapp:
            raise HTTPException(status_code=400, detail="Invalid WhatsApp number")
        vendor = models.Vendor(name=name, whatsapp=formatted_whatsapp, location=location or None)
        db.add(vendor)
        db.commit()
        db.refresh(vendor)
    elif location and not vendor.location:
        # Vendor row already existed (e.g. auto-created via a legacy path) but
        # had no location yet — fill it in rather than silently discarding
        # what this signup/upgrade just provided.
        vendor.location = location
        db.commit()
        db.refresh(vendor)
    return vendor

def hash_password(pw: str) -> str:
    return pwd_context.hash(pw)

def verify_password(pw: str, hashed: str) -> bool:
    return pwd_context.verify(pw, hashed)

import jwt
from jwt import PyJWKClient
from datetime import datetime, timedelta, date, timezone
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_auth_requests

# Cached across requests — fetches/refreshes Apple's public signing keys
# (https://appleid.apple.com/auth/keys) lazily and keeps them around instead
# of hitting Apple on every sign-in.
_apple_jwks_client = PyJWKClient("https://appleid.apple.com/auth/keys")

def make_token(payload: dict) -> str:
    payload = dict(payload)
    payload["exp"] = datetime.utcnow() + timedelta(seconds=JWT_EXP_SECONDS)
    payload["iat"] = datetime.utcnow()
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")

def parse_token(token: str, db: Session) -> dict:
    try:
        # Check blacklist
        blacklisted = db.query(models.BlacklistedToken).filter(models.BlacklistedToken.token == token).first()
        if blacklisted:
            raise HTTPException(status_code=401, detail="Token has been revoked")
            
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

def get_current_user(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1]
    # Token validation + blacklist check always runs — never cached
    payload = parse_token(token, db)
    uid = payload.get("uid")

    cached = cache.user_get(uid)
    if cached is not None:
        return cached

    # is_deleted excluded here (not just at the /auth/me level) so every other
    # still-valid token for a deleted account — other devices, other sessions —
    # stops authenticating too, not just the one used to call DELETE /auth/me.
    user = db.query(models.User).filter(models.User.id == uid, models.User.is_deleted == False).first()
    if user:
        cached_user = cache.CachedUser(
            id=user.id,
            email=user.email,
            is_vendor=user.is_vendor,
            is_admin=user.is_admin,
            vendor_id=user.vendor_id,
        )
        cache.user_set(uid, cached_user)
        return cached_user
    return None

def require_admin(current_user: Optional[models.User] = Depends(get_current_user)) -> models.User:
    if not current_user or not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user

def require_vendor(current_user: Optional[models.User] = Depends(get_current_user)) -> models.User:
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not current_user.is_vendor or not current_user.vendor_id:
        raise HTTPException(status_code=403, detail="Vendor account required")
    return current_user

def get_optional_user(
    request: Request,
    db: Session = Depends(get_db)
) -> Optional[models.User]:
    """Silently attempts to get user, returns None if auth fails or token is missing."""
    try:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return None
        token = auth_header.replace("Bearer ", "")
        payload = parse_token(token, db)
        user = db.query(models.User).filter(
            models.User.id == payload.get("uid"), models.User.is_deleted == False
        ).first()
        return user
    except Exception:
        return None

@app.post("/auth/logout")
def logout(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=400, detail="No token provided")
    token = authorization.split(" ", 1)[1]
    
    # Add to blacklist
    blacklisted = models.BlacklistedToken(token=token, blacklisted_on=time.time())
    db.add(blacklisted)
    db.commit()
    logger.info("User logged out, token blacklisted")
    return {"message": "Logged out successfully"}

def seed_demo_data(db: Session):
    if db.query(models.Item).count() > 0:
        return
    vendor = db.query(models.Vendor).filter(models.Vendor.name == "Demo Vendor").first()
    if not vendor:
        vendor = models.Vendor(name="Demo Vendor", whatsapp="+2348000000000")
        db.add(vendor)
        db.commit()
        db.refresh(vendor)
    items = [
        {"name": "Vintage Denim Jacket", "price": 150000.0, "size": "M", "market": "Yaba", "url": "https://images.unsplash.com/photo-1516826957135-0b3a29f9c6aa?q=80&w=800&auto=format&fit=crop"},
        {"name": "Classic Blazer", "price": 320000.0, "size": "L", "market": "Kampala", "url": "https://images.unsplash.com/photo-1520974741222-0d24bd5f4a30?q=80&w=800&auto=format&fit=crop"},
        {"name": "Mesh Top", "price": 90000.0, "size": "S", "market": "Ikeja", "url": "https://images.unsplash.com/photo-1520975693418-4596b06eb8b4?q=80&w=800&auto=format&fit=crop"},
        {"name": "Minimalist Sneakers", "price": 280000.0, "size": "42", "market": "Surulere", "url": "https://images.unsplash.com/photo-1519741491150-2916f67b63a4?q=80&w=800&auto=format&fit=crop"},
        {"name": "Quarterzip Sweater", "price": 120000.0, "size": "XL", "market": "Yaba", "url": "https://images.unsplash.com/photo-1578939662863-5cd416d45a69?q=80&w=800&auto=format&fit=crop"}
    ]
    if not os.path.exists(IMAGES_DIR):
        os.makedirs(IMAGES_DIR)
    for idx, d in enumerate(items, start=1):
        filename = f"demo_{idx}.jpg"
        path = os.path.join(IMAGES_DIR, filename)
        try:
            urllib.request.urlretrieve(d["url"], path)
        except Exception:
            img = Image.new("RGB", (800, 1000), (230, 230, 230))
            img.save(path)
        
        # Also need embedding for demo items
        try:
            with open(path, "rb") as f:
                emb = search_engine.get_image_embedding_from_file(f)
        except Exception:
            emb = np.zeros(512)

        db_item = models.Item(
            name=d["name"],
            price=d["price"],
            size=d["size"],
            market=d["market"],
            description=None,
            image_path=filename,
            vendor_id=vendor.id,
            embedding=emb.tolist()
        )
        db.add(db_item)
    db.commit()

def cleanup_demo_items(db: Session):
    try:
        demo_vendor = db.query(models.Vendor).filter(models.Vendor.name == "Demo Vendor").first()
        if not demo_vendor:
            return
        # Fetch items for demo vendor
        demo_items = db.query(models.Item).filter(models.Item.vendor_id == demo_vendor.id).all()
        demo_item_ids = [it.id for it in demo_items]
        # Delete image files
        for it in demo_items:
            try:
                if it.image_path and os.path.exists(it.image_path):
                    os.remove(it.image_path)
            except Exception:
                pass
        # Remove items
        for it in demo_items:
            db.delete(it)
        db.commit()
        # Remove vendor
        db.delete(demo_vendor)
        db.commit()
        # Remove any leftover demo_* files in images
        try:
            for fname in os.listdir(IMAGES_DIR):
                if fname.startswith("demo_"):
                    fpath = os.path.join(IMAGES_DIR, fname)
                    if os.path.isfile(fpath):
                        os.remove(fpath)
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Cleanup demo items failed: {e}")

import clustering

def _run_style_discovery_task():
    db = SessionLocal()
    try:
        clustering.run_clustering(db, search_engine)
        # Update last run timestamp
        last_run = db.query(models.AppSetting).filter(models.AppSetting.key == "last_style_discovery").first()
        if not last_run:
            last_run = models.AppSetting(key="last_style_discovery", value_float=time.time())
            db.add(last_run)
        else:
            last_run.value_float = time.time()
        db.commit()
    except Exception as e:
        logger.error(f"Style discovery task failed: {e}")
    finally:
        db.close()

@app.on_event("startup")
def startup_event():
    db = next(get_db())
    if SEED_DEMO:
        logger.info("Seeding demo data...")
        seed_demo_data(db)
    
    # Check if we should run style discovery (every 2 days)
    last_run_setting = db.query(models.AppSetting).filter(models.AppSetting.key == "last_style_discovery").first()
    now = time.time()
    two_days_sec = 2 * 24 * 60 * 60
    
    if not last_run_setting or (now - (last_run_setting.value_float or 0)) > two_days_sec:
        logger.info("Starting initial style discovery...")
        # Run in a separate thread/task so startup isn't blocked
        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, _run_style_discovery_task)

@app.get("/outfit-styles", response_model=List[schemas.StyleCategory])
def get_outfit_styles(db: Session = Depends(get_db), current_user = Depends(get_optional_user)):
    """Returns approved styles for users, and all styles for admins."""
    if current_user and current_user.is_admin:
        styles = db.query(models.StyleCategory).order_by(models.StyleCategory.is_approved.asc(), models.StyleCategory.id.desc()).all()
    else:
        styles = db.query(models.StyleCategory).filter(models.StyleCategory.is_approved == True).all()

    result = []
    for style in styles:
        sample_items = []
        if not style.cover_image_path:
            sample_ids = json.loads(style.sample_item_ids or '[]')[:3]
            if sample_ids:
                items_q = (
                    db.query(models.Item)
                    .options(defer(models.Item.embedding), selectinload(models.Item.images), selectinload(models.Item.vendor))
                    .outerjoin(models.Vendor, models.Item.vendor_id == models.Vendor.id)
                    .filter(models.Item.id.in_(sample_ids))
                    .filter(models.Item.is_hidden == False)
                    .filter(models.Item.quantity > 0)
                    .filter(or_(models.Item.vendor_id == None, _vendor_visible_filter()))
                    .all()
                )
                item_map = {i.id: i for i in items_q}
                sample_items = [serialize_item(item_map[sid]) for sid in sample_ids if sid in item_map]
        result.append(schemas.StyleCategory(
            id=style.id,
            name=style.name,
            slug=style.slug,
            description=style.description,
            is_approved=style.is_approved,
            sample_item_ids=style.sample_item_ids,
            cover_image_path=style.cover_image_path,
            cover_cloudinary_id=style.cover_cloudinary_id,
            cover_fallback_url=cloudinary_fallback_url(style.cover_cloudinary_id)
                if storage.is_r2_url(style.cover_image_path) else None,
            top_cluster_id=style.top_cluster_id,
            bottom_cluster_id=style.bottom_cluster_id,
            accessory_cluster_id=style.accessory_cluster_id,
            created_at=style.created_at,
            updated_at=style.updated_at,
            sample_items=sample_items,
        ))
    return result

@app.get("/outfit-styles/{slug}/items", response_model=schemas.StyleCategoryItems)
def get_style_items(slug: str, db: Session = Depends(get_db)):
    """Returns curated pools of items for a style builder based on linked clusters."""
    style = db.query(models.StyleCategory).filter(models.StyleCategory.slug == slug).first()
    if not style:
        raise HTTPException(status_code=404, detail="Style not found")
    
    def get_cluster_items(cluster: models.VisualCluster, item_type: str, limit: int = 8):
        if not cluster or cluster.centroid_embedding is None:
            return []
        
        centroid_str = "[" + ",".join(str(x) for x in cluster.centroid_embedding) + "]"
        # No JOIN here — same HNSW-index reasoning as search_items' vector
        # branch. Over-fetch and filter vendor visibility in Python, since
        # some candidates may drop out below the requested limit.
        items = (
            db.query(models.Item)
            .options(defer(models.Item.embedding), selectinload(models.Item.images), selectinload(models.Item.vendor))
            .filter(models.Item.item_type == item_type)
            .filter(models.Item.embedding.isnot(None))
            .filter(models.Item.is_hidden == False)
            .order_by(text(f"embedding <=> '{centroid_str}'::vector"))
            .limit(limit * 2)
            .all()
        )
        return [
            it for it in items
            if it.quantity > 0 and (it.vendor_id is None or _vendor_is_visible(it.vendor))
        ][:limit]

    return schemas.StyleCategoryItems(
        tops=[serialize_item(i) for i in get_cluster_items(style.top_cluster, "top")],
        bottoms=[serialize_item(i) for i in get_cluster_items(style.bottom_cluster, "bottom")],
        accessories=[serialize_item(i) for i in get_cluster_items(style.accessory_cluster, "accessory")]
    )

@app.post("/geocode/reverse", response_model=schemas.ReverseGeocodeResponse)
@limiter.limit("10/minute")
def reverse_geocode(request: Request, body: schemas.ReverseGeocodeRequest):
    # No auth required: used from the vendor signup form, before an account exists.
    if not settings.GOOGLE_MAPS_API_KEY:
        raise HTTPException(status_code=503, detail="Location lookup is not configured")
    try:
        resp = requests.get(
            "https://maps.googleapis.com/maps/api/geocode/json",
            params={"latlng": f"{body.lat},{body.lng}", "key": settings.GOOGLE_MAPS_API_KEY},
            timeout=5,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException:
        logger.exception("Reverse geocode request failed")
        raise HTTPException(status_code=502, detail="Could not reach location lookup service")

    if data.get("status") != "OK" or not data.get("results"):
        raise HTTPException(status_code=404, detail="Could not determine address for this location")

    return schemas.ReverseGeocodeResponse(address=data["results"][0]["formatted_address"])

def _places_new_request(method_path: str, body: dict, field_mask: str):
    """Shared plumbing for the Places API (New) REST surface — distinct from
    the legacy Geocoding API used by reverse_geocode above. Raises a 503 (not
    a 502) whenever the call can't be fulfilled, including when the Places
    API (New) product itself isn't yet enabled on the GCP project, so the
    frontend can treat "not configured" and "temporarily unreachable" the
    same way: hide the affected UI instead of showing a raw error."""
    if not settings.GOOGLE_MAPS_API_KEY:
        raise HTTPException(status_code=503, detail="Address search is not configured")
    try:
        resp = requests.post(
            f"https://places.googleapis.com/v1/{method_path}",
            json=body,
            headers={
                "X-Goog-Api-Key": settings.GOOGLE_MAPS_API_KEY,
                "X-Goog-FieldMask": field_mask,
                "Content-Type": "application/json",
            },
            timeout=5,
        )
    except requests.RequestException:
        logger.exception("Places API (New) request failed")
        raise HTTPException(status_code=503, detail="Address search is temporarily unavailable")

    if resp.status_code != 200:
        # Covers both API_KEY_SERVICE_BLOCKED (Places API (New) not enabled
        # yet on this project) and any other provider-side failure.
        logger.warning("Places API (New) returned %d: %s", resp.status_code, resp.text[:300])
        raise HTTPException(status_code=503, detail="Address search is temporarily unavailable")

    return resp.json()

@app.post("/geocode/autocomplete", response_model=schemas.PlaceAutocompleteResponse)
@limiter.limit("30/minute")
def geocode_autocomplete(request: Request, body: schemas.PlaceAutocompleteRequest):
    # No auth required: buyers resolve a delivery location before/while filling
    # out the checkout form.
    data = _places_new_request(
        "places:autocomplete",
        {
            "input": body.input,
            "sessionToken": body.session_token,
            "includedRegionCodes": ["ug"],
            "locationBias": {
                "circle": {
                    "center": {"latitude": settings.COLLECTION_POINT_LAT, "longitude": settings.COLLECTION_POINT_LNG},
                    "radius": 50000.0,
                }
            },
        },
        field_mask="suggestions.placePrediction.placeId,suggestions.placePrediction.text",
    )
    predictions = [
        schemas.PlacePrediction(
            description=s["placePrediction"]["text"]["text"],
            place_id=s["placePrediction"]["placeId"],
        )
        for s in data.get("suggestions", [])
        if "placePrediction" in s
    ]
    return schemas.PlaceAutocompleteResponse(predictions=predictions)

@app.post("/geocode/place-details", response_model=schemas.PlaceDetailsResponse)
@limiter.limit("30/minute")
def geocode_place_details(request: Request, body: schemas.PlaceDetailsRequest):
    if not settings.GOOGLE_MAPS_API_KEY:
        raise HTTPException(status_code=503, detail="Address search is not configured")
    try:
        resp = requests.get(
            f"https://places.googleapis.com/v1/places/{body.place_id}",
            params={"sessionToken": body.session_token},
            headers={
                "X-Goog-Api-Key": settings.GOOGLE_MAPS_API_KEY,
                "X-Goog-FieldMask": "formattedAddress,location",
            },
            timeout=5,
        )
    except requests.RequestException:
        logger.exception("Places API (New) place-details request failed")
        raise HTTPException(status_code=503, detail="Address search is temporarily unavailable")

    if resp.status_code != 200:
        logger.warning("Places API (New) place-details returned %d: %s", resp.status_code, resp.text[:300])
        raise HTTPException(status_code=503, detail="Address search is temporarily unavailable")

    data = resp.json()
    location = data.get("location") or {}
    if "latitude" not in location or "longitude" not in location:
        raise HTTPException(status_code=404, detail="Could not determine coordinates for this place")

    return schemas.PlaceDetailsResponse(
        address=data.get("formattedAddress", ""),
        lat=location["latitude"],
        lng=location["longitude"],
    )

@app.post("/auth/register", response_model=schemas.UserInfo)
@limiter.limit("5/minute")
def register(request: Request, user: schemas.UserCreate, db: Session = Depends(get_db)):
    logger.info(f"Registering new user: {user.email}")
    existing = db.query(models.User).filter(models.User.email == user.email).first()
    if existing:
        logger.warning(f"Registration failed: Email {user.email} already exists")
        raise HTTPException(status_code=400, detail="Email already registered")
    vendor_id = None
    vendor_name = None
    vendor_whatsapp = None
    if user.is_vendor:
        name = user.vendor_name or user.email.split("@")[0]
        vendor = get_or_create_vendor(db, name, user.vendor_whatsapp or "", user.vendor_location)
        vendor_id = vendor.id
        vendor_name = vendor.name
        vendor_whatsapp = vendor.whatsapp
        try:
            _issue_vendor_verify_sms(db, vendor)
        except Exception as e:
            # Best-effort — a vendor with no working SMS route can still self-serve
            # a resend later from their settings panel; must never block signup.
            logger.error(f"Auto verification SMS failed for vendor {vendor.id}: {str(e)}", exc_info=True)
    u = models.User(email=user.email, hashed_password=hash_password(user.password), is_vendor=user.is_vendor, vendor_id=vendor_id)
    db.add(u)
    db.commit()
    db.refresh(u)
    logger.info(f"User registered successfully: {u.id}")
    return schemas.UserInfo(
        id=u.id, email=u.email, is_vendor=u.is_vendor,
        vendor_name=vendor_name, vendor_whatsapp=vendor_whatsapp,
        is_premium=vendor_premium.is_vendor_premium(db, vendor_id),
    )

@app.post("/auth/login", response_model=schemas.Token)
@limiter.limit("10/minute")
def login(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    logger.info(f"Login attempt: {email}")
    if len(password) > 72:
        raise HTTPException(status_code=400, detail="Password too long (max 72 chars)")
    u = db.query(models.User).filter(models.User.email == email).first()
    if not u or not u.hashed_password or not verify_password(password, u.hashed_password):
        logger.warning(f"Login failed: Invalid credentials for {email}")
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = make_token({"uid": u.id})
    logger.info(f"Login successful: {u.id}")
    return schemas.Token(access_token=token)

@app.post("/auth/google", response_model=Union[schemas.GoogleAuthResponse, schemas.GoogleAuthNeedsConfirmation])
@limiter.limit("10/minute")
def google_auth(request: Request, body: schemas.GoogleAuthRequest, db: Session = Depends(get_db)):
    valid_audiences = [
        aud for aud in (settings.GOOGLE_CLIENT_ID, settings.GOOGLE_IOS_CLIENT_ID, settings.GOOGLE_ANDROID_CLIENT_ID)
        if aud
    ]
    try:
        payload = google_id_token.verify_oauth2_token(
            body.credential, google_auth_requests.Request(), valid_audiences,
            clock_skew_in_seconds=30,
        )
    except ValueError as e:
        logger.warning(f"Google auth failed: invalid credential ({e})")
        raise HTTPException(status_code=401, detail="Invalid Google token")

    if not payload.get("email_verified"):
        raise HTTPException(status_code=401, detail="Google email is not verified")

    sub = payload["sub"]
    email = payload["email"]

    u = db.query(models.User).filter(models.User.google_sub == sub).first()
    is_new_user = False
    if not u:
        u = db.query(models.User).filter(models.User.email == email).first()
        if u:
            # Existing password account signing in with Google for the first time — link it.
            u.google_sub = sub
            db.commit()
            logger.info(f"Linked Google identity to existing user: {u.id}")
        elif not body.confirm_signup:
            return schemas.GoogleAuthNeedsConfirmation(email=email)
        else:
            u = models.User(email=email, google_sub=sub, hashed_password=None, is_vendor=False)
            db.add(u)
            db.commit()
            db.refresh(u)
            is_new_user = True
            logger.info(f"Registered new user via Google: {u.id}")

    token = make_token({"uid": u.id})
    logger.info(f"Google login successful: {u.id}")
    return schemas.GoogleAuthResponse(access_token=token, is_new_user=is_new_user)

@app.post("/auth/apple", response_model=Union[schemas.AppleAuthResponse, schemas.AppleAuthNeedsConfirmation])
@limiter.limit("10/minute")
def apple_auth(request: Request, body: schemas.AppleAuthRequest, db: Session = Depends(get_db)):
    try:
        signing_key = _apple_jwks_client.get_signing_key_from_jwt(body.identity_token)
        payload = jwt.decode(
            body.identity_token, signing_key.key, algorithms=["RS256"],
            audience=settings.APPLE_BUNDLE_ID, issuer="https://appleid.apple.com",
        )
    except Exception as e:
        logger.warning(f"Apple auth failed: invalid credential ({e})")
        raise HTTPException(status_code=401, detail="Invalid Apple token")

    # Present on every identity token (not just the first sign-in) as long as
    # the EMAIL scope was requested — unlike fullName, which Apple only ever
    # returns once, on the client side, at the moment of first authorization.
    email = payload.get("email")
    if not email:
        raise HTTPException(status_code=401, detail="Apple did not provide an email for this account")

    sub = payload["sub"]

    u = db.query(models.User).filter(models.User.apple_sub == sub).first()
    is_new_user = False
    if not u:
        u = db.query(models.User).filter(models.User.email == email).first()
        if u:
            # Existing password/Google account signing in with Apple for the first time — link it.
            u.apple_sub = sub
            db.commit()
            logger.info(f"Linked Apple identity to existing user: {u.id}")
        elif not body.confirm_signup:
            return schemas.AppleAuthNeedsConfirmation(email=email)
        else:
            u = models.User(email=email, apple_sub=sub, hashed_password=None, is_vendor=False)
            db.add(u)
            db.commit()
            db.refresh(u)
            is_new_user = True
            logger.info(f"Registered new user via Apple: {u.id}")

    token = make_token({"uid": u.id})
    logger.info(f"Apple login successful: {u.id}")
    return schemas.AppleAuthResponse(access_token=token, is_new_user=is_new_user)

@app.post("/auth/vendor-upgrade", response_model=schemas.UserInfo)
def vendor_upgrade(body: schemas.VendorUpgrade, current = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if current.is_vendor:
        raise HTTPException(status_code=400, detail="Account is already a vendor")

    # `current` is a cache.CachedUser (see get_current_user) — a detached
    # dataclass copy, not a session-tracked row. Mutating it directly is a
    # no-op against the database: db.commit() below would have nothing to
    # flush for the user, silently leaving is_vendor/vendor_id unchanged in
    # Postgres while the cached copy (and this response) claim success. Must
    # load and mutate the real row instead.
    user = db.query(models.User).filter(models.User.id == current.id).first()
    vendor = get_or_create_vendor(db, body.vendor_name, body.vendor_whatsapp, body.vendor_location)
    user.is_vendor = True
    user.vendor_id = vendor.id
    db.commit()
    cache.user_invalidate(user.id)
    logger.info(f"User upgraded to vendor: {current.id}")
    try:
        _issue_vendor_verify_sms(db, vendor)
    except Exception as e:
        logger.error(f"Auto verification SMS failed for vendor {vendor.id}: {str(e)}", exc_info=True)

    return schemas.UserInfo(
        id=user.id, email=user.email, is_vendor=user.is_vendor,
        is_admin=user.is_admin, vendor_name=vendor.name, vendor_whatsapp=vendor.whatsapp,
        is_premium=vendor_premium.is_vendor_premium(db, vendor.id),
    )

@app.get("/auth/me", response_model=schemas.UserInfo)
def me(current = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current:
        raise HTTPException(status_code=401, detail="Unauthorized")

    cached = cache.me_get(current.id)
    if cached is not None:
        return cached

    vendor_name = None
    vendor_whatsapp = None
    if current.vendor_id:
        v = db.query(models.Vendor).filter(models.Vendor.id == current.vendor_id).first()
        if v:
            vendor_name = v.name
            vendor_whatsapp = v.whatsapp

    result = schemas.UserInfo(
        id=current.id, email=current.email,
        is_vendor=current.is_vendor, is_admin=current.is_admin,
        vendor_name=vendor_name, vendor_whatsapp=vendor_whatsapp,
        is_premium=vendor_premium.is_vendor_premium(db, current.vendor_id),
    )
    cache.me_set(current.id, result)
    return result

@app.delete("/auth/me", status_code=204)
def delete_own_account(
    authorization: Optional[str] = Header(None),
    current_user = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Self-serve account deletion — required by Google Play's account
    deletion policy for apps that support account creation. Since the mobile
    app and website share this same login, hitting this from either place
    satisfies both the "in-app" and "web-reachable" requirements at once.

    PII is scrubbed rather than the row deleted outright — order/financial
    records referencing this user must survive per the Terms' 7-year
    retention commitment (clause 13.2). A vendor account is refused deletion
    while it has a wallet balance, an unresolved withdrawal, or an order
    still in flight, so money never ends up orphaned mid-transaction; the
    error tells them exactly what to resolve first."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    user = db.query(models.User).filter(models.User.id == current_user.id).with_for_update().first()
    if not user or user.is_deleted:
        raise HTTPException(status_code=404, detail="Account not found")

    vendor = None
    if user.vendor_id:
        vendor = db.query(models.Vendor).filter(models.Vendor.id == user.vendor_id).first()
    if vendor:
        balance = _vendor_wallet_balance(db, vendor.id)
        if balance > 0:
            raise HTTPException(status_code=409, detail=f"You have a wallet balance of UGX {balance:,.0f}. Withdraw it before deleting your account.")
        unresolved_withdrawal = (
            db.query(models.VendorWithdrawal)
            .filter(models.VendorWithdrawal.vendor_id == vendor.id, models.VendorWithdrawal.status.in_(("pending_approval", "processing")))
            .first()
        )
        if unresolved_withdrawal:
            raise HTTPException(status_code=409, detail="You have a withdrawal in progress. Please wait for it to resolve before deleting your account.")
        active_order = (
            db.query(models.Order)
            .filter(models.Order.vendor_id == vendor.id, models.Order.status.in_(("paid", "picked_up")))
            .first()
        )
        if active_order:
            raise HTTPException(status_code=409, detail="You have an order still in progress. Please wait for it to be delivered before deleting your account.")

    # Scrub PII, keep the row (and anything referencing it — orders, wardrobe,
    # reports, wallet transactions) intact. The scrubbed email stays unique so
    # the address is free for the person to register again if they choose to.
    user.email = f"deleted-user-{user.id}@thrifter.invalid"
    user.hashed_password = None
    user.google_sub = None
    user.apple_sub = None
    user.is_deleted = True
    user.deleted_at = datetime.utcnow()
    if vendor:
        # Same treatment as an admin deactivating a vendor — see
        # admin_toggle_vendor — so this vendor's listings disappear from
        # every buyer-facing surface immediately.
        vendor.is_active = False
    db.commit()

    cache.user_invalidate(user.id)
    if vendor:
        cache.feed_invalidate_all()
        cache.search_invalidate_all()
        cache.admin_stats_invalidate()
        for item in vendor.items:
            cache.item_invalidate(item.id)

    # Terminate the current session immediately, same as /auth/logout.
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1]
        db.add(models.BlacklistedToken(token=token, blacklisted_on=time.time()))
        db.commit()

    return Response(status_code=204)

def validate_item_fields(name: str, description: Optional[str]) -> str:
    """Form fields bypass Pydantic body validation, so enforce the same limits
    as schemas.ItemBase here. Returns the cleaned name."""
    name = name.strip()
    if not (2 <= len(name) <= 100):
        raise HTTPException(status_code=400, detail="Item name must be between 2 and 100 characters")
    if description and len(description) > 1000:
        raise HTTPException(status_code=400, detail="Description must be at most 1000 characters")
    return name


def _posthog_capture(event: str, properties: dict) -> None:
    """Best-effort server-side PostHog event. Never raises."""
    if not settings.POSTHOG_PROJECT_API_KEY:
        return
    try:
        body = json.dumps({
            "api_key": settings.POSTHOG_PROJECT_API_KEY,
            "event": event,
            "distinct_id": "backend",
            "properties": properties,
        }).encode()
        req = urllib.request.Request(
            f"{settings.POSTHOG_CAPTURE_HOST}/capture/",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        logger.warning(f"PostHog capture failed for {event}: {e}")


def cloudinary_backup(image_bytes: bytes, folder: str, context: str) -> Optional[str]:
    """Best-effort upload of an original to Cloudinary — the fallback store for
    users on ISPs that block the R2 domain. Returns the public_id, or None on
    failure: the asset then simply has no fallback until backfilled (rows with
    a NULL cloudinary_public_id are the backfill worklist). Never raises."""
    if not settings.CLOUDINARY_CLOUD_NAME:
        return None
    try:
        result = cloudinary.uploader.upload(
            io.BytesIO(image_bytes),
            folder=folder,
            # Cap stored size: the fallback never serves wider than w800
            transformation=[{"width": 1000, "crop": "limit"}, {"quality": "auto"}],
        )
        return result["public_id"]
    except Exception as e:
        logger.warning(f"Cloudinary backup failed ({context}): {e}")
        _posthog_capture("cloudinary_backup_failed", {"context": context, "error": str(e)[:300]})
        return None


def cloudinary_fallback_url(public_id: Optional[str]) -> Optional[str]:
    if not public_id or not settings.CLOUDINARY_CLOUD_NAME:
        return None
    return cloudinary_url(public_id, secure=True)[0]


def _display_image(item: models.Item):
    """Returns (image_path, cloudinary_public_id, fallback_url) for an item's
    primary/display image, bridging the legacy columns and the ItemImage table."""
    item_images = list(item.images) if hasattr(item, 'images') else []
    primary = next((img for img in item_images if img.is_primary), None) or (item_images[0] if item_images else None)

    if primary:
        image_path = primary.image_path
        cloudinary_id = primary.cloudinary_public_id
        fallback_url = cloudinary_fallback_url(primary.cloudinary_public_id) if storage.is_r2_url(primary.image_path) else None
    else:
        image_path = item.image_path
        cloudinary_id = item.cloudinary_public_id
        fallback_url = cloudinary_fallback_url(item.cloudinary_public_id) if storage.is_r2_url(item.image_path) else None

    return image_path, cloudinary_id, fallback_url


def _serialize_item_images(item: models.Item) -> List[schemas.ItemImage]:
    if not hasattr(item, 'images'):
        return []
    return [
        schemas.ItemImage(
            id=img.id,
            image_path=img.image_path,
            cloudinary_public_id=img.cloudinary_public_id,
            # Only R2-era images need a fallback; legacy paths already point at Cloudinary
            fallback_url=cloudinary_fallback_url(img.cloudinary_public_id)
                if storage.is_r2_url(img.image_path) else None,
            is_primary=img.is_primary
        ) for img in item.images
    ]

def serialize_item(item: models.Item) -> schemas.Item:
    vendor_name = item.vendor.name if item.vendor else None
    vendor_whatsapp = item.vendor.whatsapp if item.vendor else None

    images = _serialize_item_images(item)

    display_image_path, display_cloudinary_id, display_fallback_url = _display_image(item)

    return schemas.Item(
        id=item.id,
        vendor_id=item.vendor_id,
        # Truncate defensively: one over-long row must never 500 a whole feed
        name=(item.name or "")[:100],
        price=item.price,
        size=item.size,
        market=item.market,
        item_type=item.item_type or "top",
        description=item.description[:1000] if item.description else None,
        image_path=display_image_path,
        cloudinary_public_id=display_cloudinary_id,
        fallback_url=display_fallback_url,
        images=images,
        vendor_name=vendor_name,
        vendor_whatsapp=vendor_whatsapp,
        whatsapp=vendor_whatsapp or None,
        status=item.status or "available",
        quantity=item.quantity if item.quantity is not None else 1,
        is_hidden=bool(item.is_hidden)
    )

def _personalised_feed(
    db: Session,
    wardrobe_items,
    user_id: int,
    skip: int,
    limit: int,
    seed: float,
    base_query
):
    import numpy as np

    # 1. Fetch wardrobe item embeddings
    wardrobe_item_ids = [w.item_id for w in wardrobe_items]
    
    items_with_embeddings = (
        db.query(models.Item)
        .filter(models.Item.id.in_(wardrobe_item_ids))
        .filter(models.Item.embedding.isnot(None))
        .all()
    )

    if not items_with_embeddings:
        # No embeddings available — fall back to random
        db.execute(text(f"SELECT setseed({seed})"))
        return base_query.order_by(func.random()).offset(skip).limit(limit).all()

    # 2. Build weighted style profile (linear recency bias)
    # wardrobe_items is ordered by id desc (most recent first)
    n = len(items_with_embeddings)
    
    id_to_rank = {
        w.item_id: (len(wardrobe_items) - idx)  # rank n down to 1
        for idx, w in enumerate(wardrobe_items)
    }

    total_weight = 0.0
    profile_vector = np.zeros(512, dtype=np.float64)

    for item in items_with_embeddings:
        weight = id_to_rank.get(item.id, 1)
        emb = np.array(item.embedding, dtype=np.float64)
        profile_vector += weight * emb
        total_weight += weight

    profile_vector /= total_weight

    # Normalise the profile vector
    norm = np.linalg.norm(profile_vector)
    if norm > 0:
        profile_vector /= norm

    profile_str = "[" + ",".join(str(x) for x in profile_vector.tolist()) + "]"

    # 3. Determine discovery mix ratio
    # Gradual fade: page 1 = 90% similar, fades to 10% by page 10+
    page = (skip // limit) + 1 if limit > 0 else 1
    similar_ratio = max(0.1, 0.9 - (page - 1) * 0.08)
    similar_count = round(limit * similar_ratio)
    random_count = limit - similar_count

    # 4. IDs to exclude
    exclude_ids = set(wardrobe_item_ids)

    # 5. Fetch similar items
    similar_items = (
        base_query
        .filter(models.Item.embedding.isnot(None))
        .filter(~models.Item.id.in_(exclude_ids))
        .order_by(
            text(f"embedding <=> '{profile_str}'::vector")
        )
        .offset(skip)
        .limit(similar_count)
        .all()
    )

    # If the embedding pool is shallower than skip+similar_count, fill the gap
    # with extra random items so the page always reaches `limit` items
    actual_random_count = limit - len(similar_items)
    similar_ids = {i.id for i in similar_items}

    # 6. Fetch random discovery items (exclude already-included similar items)
    db.execute(text(f"SELECT setseed({seed})"))
    random_items = (
        base_query
        .filter(~models.Item.id.in_(exclude_ids | similar_ids))
        .order_by(func.random())
        .offset(skip)
        .limit(actual_random_count)
        .all()
    )

    # 7. Merge
    result = similar_items + random_items

    # 8. Infinite scroll safety net
    if not result:
        db.execute(text(f"SELECT setseed({seed})"))
        result = (
            base_query
            .filter(~models.Item.id.in_(exclude_ids))
            .order_by(func.random())
            .offset(skip)
            .limit(limit)
            .all()
        )

    return result

@app.get("/items", response_model=List[schemas.Item])
def read_items(
    skip: int = 0,
    limit: int = 100,
    vendor: Optional[str] = None,
    seed: Optional[float] = None,
    sort: str = "random",
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    # Check feed cache
    user_segment = f"u{current_user.id}" if current_user else "anon"
    price_key = f"{int(min_price) if min_price is not None else ''}_{int(max_price) if max_price is not None else ''}"
    feed_key = f"{user_segment}:{skip}:{limit}:{sort}:{vendor or ''}:{round(seed or 0.5, 6)}:{price_key}"
    cached_feed = cache.feed_get(feed_key)
    if cached_feed is not None:
        return cached_feed

    # Base query
    query = db.query(models.Item).options(
        defer(models.Item.embedding),
        selectinload(models.Item.images),
        selectinload(models.Item.vendor),
    )

    if vendor:
        # Allow a vendor to see their own items even when their account is hidden
        is_own_vendor = bool(
            current_user and current_user.vendor_id and
            db.query(models.Vendor).filter(
                models.Vendor.id == current_user.vendor_id,
                models.Vendor.name.ilike(f"%{vendor}%")
            ).first()
        )
        # Lazy premium/limit resync — only done for vendor-scoped requests, not
        # the general feed, since resyncing every vendor on every feed page
        # would be prohibitively expensive.
        vendor_row = db.query(models.Vendor).filter(models.Vendor.name.ilike(f"%{vendor}%")).first()
        if vendor_row:
            vendor_premium.sync_vendor_item_visibility(db, vendor_row)
        query = query.join(models.Vendor).filter(models.Vendor.name.ilike(f"%{vendor}%"))
        if not is_own_vendor:
            query = query.filter(_vendor_visible_filter(), models.Item.is_hidden == False)
    else:
        # General feed — hide items from vendors that aren't marketplace-visible
        query = (query
            .outerjoin(models.Vendor, models.Item.vendor_id == models.Vendor.id)
            .filter(or_(models.Item.vendor_id == None, _vendor_visible_filter()))
            .filter(models.Item.is_hidden == False)
        )
        # A buyer's own vendor-block list — only applied to the general feed,
        # not a direct visit to that vendor's page (query above), so blocking
        # someone doesn't also strand a buyer unable to revisit that page to
        # unblock them later.
        if current_user:
            blocked_vendor_ids = db.query(models.VendorBlock.vendor_id).filter(models.VendorBlock.user_id == current_user.id)
            query = query.filter(~models.Item.vendor_id.in_(blocked_vendor_ids))

    # Sold-out items (quantity 0 — sold or reserved) stop being listed
    # anywhere, no exceptions — including the vendor's own view of their own
    # store. Once sold there's nothing to browse; they stay fully intact in
    # the DB and in past orders, just never rendered as a card again.
    query = query.filter(models.Item.quantity > 0)

    # Price range filter (also caps promo tab to ≤ 10 000 UGX)
    if sort == "promo":
        query = query.filter(models.Item.price <= 10000)
    if min_price is not None:
        query = query.filter(models.Item.price >= min_price)
    if max_price is not None:
        query = query.filter(models.Item.price <= max_price)

    # Vendor pages don't need personalisation or random ordering — newest first
    if vendor:
        items = query.order_by(models.Item.id.desc()).offset(skip).limit(limit).all()
        response = [serialize_item(i) for i in items]
        cache.feed_set(feed_key, response)
        return response

    # Personalized feed — only when explicitly requested via sort=for_you
    if sort == "for_you" and current_user:
        try:
            wardrobe_items = (
                db.query(models.Wardrobe)
                .filter(models.Wardrobe.user_id == current_user.id)
                .order_by(models.Wardrobe.id.desc())
                .limit(15)
                .all()
            )

            if wardrobe_items:
                results = _personalised_feed(
                    db=db,
                    wardrobe_items=wardrobe_items,
                    user_id=current_user.id,
                    skip=skip,
                    limit=limit,
                    seed=seed or 0.5,
                    base_query=query
                )
                response = [serialize_item(i) for i in results]
                cache.feed_set(feed_key, response)
                return response
        except Exception as e:
            logger.error(f"Personalized feed failed: {e}")

    # Fallback ordering logic
    if sort in ("latest", "promo"):
        items = query.order_by(models.Item.id.desc()).offset(skip).limit(limit).all()
    else:  # random or for_you (no wardrobe fallback) — seeded for consistent pagination
        db.execute(text(f"SELECT setseed({seed if seed is not None else 0.5})"))
        items = query.order_by(func.random()).offset(skip).limit(limit).all()

    response = [serialize_item(i) for i in items]
    cache.feed_set(feed_key, response)
    return response

def _vendor_visible_filter():
    """SQLAlchemy condition: vendor is eligible to show items / be found by
    buyers — active, phone-verified, and has a location on file. Launch
    criteria to keep "ghost" vendors (untested contact info) out of buyer-
    facing surfaces."""
    return and_(
        models.Vendor.is_active == True,
        models.Vendor.phone_verified_at.isnot(None),
        models.Vendor.location.isnot(None),
        models.Vendor.location != "",
    )

def _vendor_is_visible(vendor) -> bool:
    """Python-side equivalent of _vendor_visible_filter(), for branches that
    filter in Python rather than SQL (a JOIN there would break the HNSW
    index — see the comment in search_items)."""
    return bool(vendor and vendor.is_active and vendor.phone_verified_at is not None and vendor.location)

def _can_view_hidden_item(current_user: Optional[models.User], item: models.Item) -> bool:
    return bool(current_user and (current_user.is_admin or current_user.vendor_id == item.vendor_id))

@app.get("/items/{item_id}", response_model=schemas.Item)
def read_item(item_id: int, db: Session = Depends(get_db), current_user: Optional[models.User] = Depends(get_optional_user)):
    cached = cache.item_get(item_id)
    if cached is not None:
        return cached
    item = (
        db.query(models.Item)
        .options(defer(models.Item.embedding))
        .filter(models.Item.id == item_id)
        .first()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    vendor_invisible = item.vendor_id is not None and not _vendor_is_visible(item.vendor)
    if item.is_hidden or vendor_invisible:
        # 404, not 403 — don't leak that a hidden/vendor-invisible item exists to non-owners
        if not _can_view_hidden_item(current_user, item):
            raise HTTPException(status_code=404, detail="Item not found")
        return serialize_item(item)  # viewer-dependent — never cached
    result = serialize_item(item)
    cache.item_set(item_id, result)
    return result

@app.get("/api/items/{item_id}/image")
@app.get("/items/{item_id}/image")
def get_item_image_redirect(item_id: int, w: Optional[int] = None, db: Session = Depends(get_db), current_user: Optional[models.User] = Depends(get_optional_user)):
    """Redirects to the actual image URL for an item ID. Pass ?w=N to get a Cloudinary thumbnail."""
    item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not item or not item.image_path:
        raise HTTPException(status_code=404, detail="Image not found")
    if item.is_hidden and not _can_view_hidden_item(current_user, item):
        raise HTTPException(status_code=404, detail="Image not found")

    from fastapi.responses import RedirectResponse

    if item.image_path.startswith('http'):
        url = item.image_path
        if w and 'cloudinary.com' in url:
            url = url.replace('/upload/', f'/upload/w_{w},h_{w},c_fill,q_60/')
        elif w and storage.is_r2_url(url):
            url = storage.variant_url(url, w)
        return RedirectResponse(url=url)

    filename = os.path.basename(item.image_path)
    return RedirectResponse(url=f"/images/{filename}")

def _compute_and_store_embedding(item_id: int, image_bytes: bytes):
    # Runs after the response is sent. Opens its own DB session so the
    # request session is already closed and committed by the time this fires.
    db = SessionLocal()
    try:
        item = db.query(models.Item).filter(models.Item.id == item_id).first()
        if not item:
            return
        emb = search_engine.get_image_embedding_from_file(io.BytesIO(image_bytes))
        item.embedding = emb.tolist()
        db.commit()
        cache.feed_invalidate_all()
        cache.search_invalidate_all()
        logger.info(f"Embedding computed and stored for item {item_id}")
    except Exception as e:
        logger.error(f"Background embedding failed for item {item_id}: {e}", exc_info=True)
    finally:
        db.close()


@app.post("/upload", response_model=schemas.Item)
async def upload_item(
    background_tasks: BackgroundTasks,
    name: str = Form(...),
    price: float = Form(...),
    size: str = Form(...),
    market: Optional[str] = Form(None),
    item_type: str = Form("top"),
    description: str = Form(None),
    quantity: int = Form(1),
    files: List[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    if not current_user:
        logger.warning("Unauthorized upload attempt")
        raise HTTPException(status_code=401, detail="Authentication required")

    if not current_user.is_vendor:
        logger.warning(f"User {current_user.id} is not a vendor, cannot upload")
        raise HTTPException(status_code=403, detail="Vendor account required")

    if not files or len(files) == 0:
        raise HTTPException(status_code=400, detail="At least one image is required")

    if len(files) > 3:
        raise HTTPException(status_code=400, detail="Maximum 3 images allowed per item")

    name = validate_item_fields(name, description)

    if quantity < 0:
        raise HTTPException(status_code=400, detail="Quantity cannot be negative")

    logger.info(f"Uploading item '{name}' with {len(files)} images for vendor {current_user.vendor_id}")

    # Read all file bytes upfront — UploadFile streams close after the request
    file_contents = []
    for f in files:
        if f.content_type not in ("image/jpeg", "image/png", "image/jpg", "image/webp"):
            raise HTTPException(status_code=400, detail=f"File {f.filename} is not a valid image type")
        file_contents.append(await f.read())

    uploaded_assets = []
    backup_public_ids = []

    try:
        # 1. Resolve vendor — every is_vendor user already has a vendor_id
        # (set atomically at registration/vendor-upgrade), so there's no
        # "create a new vendor from this form" case to handle here. Vendor
        # profile fields (name, WhatsApp, location) are edited on the vendor's
        # own store settings page (PUT /vendor/me), not re-entered per upload.
        vendor = db.query(models.Vendor).filter(models.Vendor.id == current_user.vendor_id).first()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor account not found")

        # 1.5. Lazy premium-expiry resync, then enforce the free-tier slot limit.
        # Rejecting here — before any R2/Cloudinary upload call — means a
        # blocked vendor never wastes an upload round trip.
        # Lock the vendor row so two concurrent uploads for the same vendor
        # can't both read the same active_count before either commits (a
        # TOCTOU race that would let them jointly exceed the free limit) —
        # the second request blocks here until the first's transaction ends.
        vendor = db.query(models.Vendor).filter(models.Vendor.id == vendor.id).with_for_update().first()
        vendor_premium.sync_vendor_item_visibility(db, vendor)
        if not vendor_premium.is_vendor_premium(db, vendor.id):
            active_count = db.query(func.count(models.Item.id)).filter(
                models.Item.vendor_id == vendor.id,
                models.Item.is_hidden == False,
                models.Item.status != "sold",
            ).scalar()
            if active_count >= settings.VENDOR_FREE_ITEM_LIMIT:
                raise HTTPException(status_code=403, detail={
                    "message": f"Free accounts can list up to {settings.VENDOR_FREE_ITEM_LIMIT} active items. Upgrade to Premium for unlimited listings.",
                    "code": "slot_limit_reached",
                    "limit": settings.VENDOR_FREE_ITEM_LIMIT,
                })

        # 2. Guard against accidental double-upload (same name + price + size from same vendor)
        existing = db.query(models.Item).filter(
            models.Item.vendor_id == vendor.id,
            models.Item.name == name,
            models.Item.price == price,
            models.Item.size == size,
        ).first()
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"You already have an item called '{name}' with the same price and size (ID {existing.id}). If this is intentional, edit the name slightly to distinguish them."
            )

        # 3. Create item with a zero-vector placeholder embedding.
        # The real embedding is computed in the background after this response returns.
        embedding_dim = 512
        db_item = models.Item(
            name=name,
            price=price,
            size=size,
            market=market,
            item_type=item_type,
            description=description,
            vendor_id=vendor.id,
            quantity=quantity,
            embedding=[0.0] * embedding_dim
        )
        db.add(db_item)
        db.flush()

        # 4. Upload to both stores in parallel: R2 (primary — original + WebP
        # variants) and Cloudinary (best-effort fallback for users on ISPs that
        # block the R2 domain; cloudinary_backup never raises, a failed backup
        # leaves cloudinary_public_id NULL, which is backfillable).
        # return_exceptions=True on the R2 batch so a partial failure still
        # reports the successful uploads — they land in uploaded_assets and get
        # cleaned up on rollback, together with any Cloudinary backups.
        loop = asyncio.get_event_loop()

        upload_results, backup_ids = await asyncio.gather(
            asyncio.gather(
                *[loop.run_in_executor(None, storage.upload_image, content, "items")
                  for content in file_contents],
                return_exceptions=True
            ),
            asyncio.gather(
                *[loop.run_in_executor(None, cloudinary_backup, content, "thrifter_items", f"item '{name}'")
                  for content in file_contents]
            ),
        )
        for r in upload_results:
            if isinstance(r, str):
                uploaded_assets.append(r)
        backup_public_ids.extend(pid for pid in backup_ids if pid)
        for r in upload_results:
            if isinstance(r, BaseException):
                raise r

        for index, image_url in enumerate(upload_results):

            db.add(models.ItemImage(
                item_id=db_item.id,
                image_path=image_url,
                cloudinary_public_id=backup_ids[index],
                is_primary=(index == 0)
            ))

            if index == 0:
                db_item.image_path = image_url
                db_item.cloudinary_public_id = backup_ids[index]

        db.commit()
        db.refresh(db_item)
        logger.info(f"Item {db_item.id} created successfully with {len(files)} images")
        cache.feed_invalidate_all()
        cache.search_invalidate_all()
        cache.admin_stats_invalidate()

        # 5. Compute the real embedding in the background after the response is sent
        background_tasks.add_task(_compute_and_store_embedding, db_item.id, file_contents[0])

        return serialize_item(db_item)

    except Exception as e:
        db.rollback()
        for asset_url in uploaded_assets:
            storage.delete_image(asset_url)
        for public_id in backup_public_ids:
            try:
                cloudinary.uploader.destroy(public_id)
            except Exception:
                pass
        logger.error(f"Item upload failed: {str(e)}", exc_info=True)
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Server error during upload: {str(e)}")

# ---------------------------------------------------------------------------
# Checkout / Orders / Payments
# ---------------------------------------------------------------------------

# Uganda is East Africa Time, UTC+3 year-round (no DST), so a fixed offset is
# correct here without pulling in zoneinfo/tzdata.
EAT_OFFSET = timedelta(hours=3)

def next_delivery_day(now: Optional[datetime] = None) -> datetime:
    """Pickup/delivery is scheduled for the next day. Orders placed at or
    after 9pm East Africa Time push out to two days instead, since next-day
    dispatch isn't realistic that late in the evening."""
    now = now or datetime.utcnow()
    local_now = now + EAT_OFFSET
    offset_days = 2 if local_now.hour >= 21 else 1
    target_local = local_now + timedelta(days=offset_days)
    return target_local.replace(hour=0, minute=0, second=0, microsecond=0)

def serialize_order(order: models.Order) -> schemas.OrderOut:
    return schemas.OrderOut(
        id=order.id,
        vendor_id=order.vendor_id,
        vendor_name=order.vendor.name if order.vendor else None,
        subtotal=order.subtotal,
        status=order.status,
        items=[
            schemas.OrderItemOut(
                id=oi.id,
                item_id=oi.item_id,
                item_name_snapshot=oi.item_name_snapshot,
                price_at_purchase=oi.price_at_purchase,
                quantity=oi.quantity,
                note=oi.note,
                cancel_reason=oi.cancel_reason,
                cancel_note=oi.cancel_note,
                cancelled_at=oi.cancelled_at,
            )
            for oi in order.items
        ],
    )

def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Straight-line distance between two lat/lng points, in km."""
    r = 6371.0  # Earth's mean radius, km
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))

def _calculate_delivery_fee(lat: float, lng: float, payment_method: str) -> float:
    """Every order is consolidated at settings.COLLECTION_POINT_LAT/LNG and
    shipped to the buyer from there in one trip — so the fee is base + rate
    per km of straight-line distance, regardless of how many vendors are in
    the cart. Raises 422 past DELIVERY_MAX_RADIUS_KM rather than charging an
    ever-larger fee. Cash-on-delivery fees are rounded up to the nearest
    COD_ROUNDING_UGX so payment is exact physical cash; mobile money pays the
    precise amount digitally, so it isn't rounded."""
    distance_km = _haversine_km(settings.COLLECTION_POINT_LAT, settings.COLLECTION_POINT_LNG, lat, lng)
    if distance_km > settings.DELIVERY_MAX_RADIUS_KM:
        raise HTTPException(
            status_code=422,
            detail={
                "message": f"Sorry, we don't deliver that far yet (max {settings.DELIVERY_MAX_RADIUS_KM:g}km from our collection point).",
                "code": "delivery_out_of_range",
                "max_km": settings.DELIVERY_MAX_RADIUS_KM,
            },
        )
    fee = settings.DELIVERY_BASE_FEE_UGX + settings.DELIVERY_RATE_PER_KM_UGX * distance_km
    if payment_method == "cash_on_delivery":
        fee = math.ceil(fee / settings.COD_ROUNDING_UGX) * settings.COD_ROUNDING_UGX
    return round(fee)

def serialize_checkout(checkout: models.Checkout) -> schemas.CheckoutOut:
    return schemas.CheckoutOut(
        id=checkout.id,
        delivery_name=checkout.delivery_name,
        delivery_phone=checkout.delivery_phone,
        delivery_address=checkout.delivery_address,
        delivery_lat=checkout.delivery_lat,
        delivery_lng=checkout.delivery_lng,
        delivery_day=checkout.delivery_day,
        subtotal=checkout.subtotal,
        delivery_fee=checkout.delivery_fee,
        total_amount=checkout.total_amount,
        currency=checkout.currency,
        status=checkout.status,
        payment_method=checkout.payment_method,
        orders=[serialize_order(o) for o in checkout.orders],
    )

def _release_checkout(db: Session, checkout: models.Checkout, now: datetime, status: str) -> None:
    """End a pending checkout as `status` ('expired' or 'cancelled') and restore
    all its items' stock. Caller must hold a lock on `checkout` and confirm
    it's still 'pending'."""
    checkout.status = status
    for order in checkout.orders:
        order.status = "cancelled"
    order_items = [oi for order in checkout.orders for oi in order.items]
    restocked = False
    # Sort by item id — same deadlock-avoidance convention as create_checkout's lock
    # ordering. `or 0` handles an item deleted while this checkout was still pending
    # (item_id nulled per _detach_order_history_or_409) — ids are never 0, so it sorts
    # first with no collision, and the query below simply finds nothing for it.
    for oi in sorted(order_items, key=lambda oi: oi.item_id or 0):
        item = db.query(models.Item).filter(models.Item.id == oi.item_id).with_for_update().first()
        if item:
            was_sold_out = item.quantity == 0
            _adjust_item_stock(db, item, +oi.quantity, now)
            if was_sold_out and item.quantity > 0:
                restocked = True
    if restocked:
        # Mirror of create_checkout's sold_out invalidation — an item going
        # from invisible back to available needs the feed/search caches
        # busted immediately too, not whenever their TTL happens to expire.
        cache.feed_invalidate_all()
        cache.search_invalidate_all()

def _reclaim_expired_checkout(db: Session, checkout: models.Checkout, now: datetime) -> None:
    _release_checkout(db, checkout, now, "expired")

def _sweep_expired_checkouts_for_items(db: Session, item_ids: list, now: datetime) -> None:
    """Reclaim stock from any pending-but-expired checkout touching these items,
    so a fresh checkout attempt sees accurate availability instead of stock
    being locked forever by a checkout nobody ever paid for or retried."""
    cutoff = now - timedelta(minutes=settings.CHECKOUT_RESERVATION_MINUTES)
    stale_ids = (
        db.query(models.Checkout.id)
        .join(models.Order, models.Order.checkout_id == models.Checkout.id)
        .join(models.OrderItem, models.OrderItem.order_id == models.Order.id)
        .filter(
            models.OrderItem.item_id.in_(item_ids),
            models.Checkout.status == "pending",
            models.Checkout.created_at < cutoff,
        )
        .distinct()
        .all()
    )
    for (checkout_id,) in stale_ids:
        # Lock the Checkout row itself so two concurrent buyers sweeping the
        # same stale checkout can't both reclaim it (double-restoring stock).
        checkout = db.query(models.Checkout).filter(models.Checkout.id == checkout_id).with_for_update().first()
        if checkout and checkout.status == "pending":
            _reclaim_expired_checkout(db, checkout, now)

@app.post("/checkout", response_model=schemas.CheckoutOut)
@limiter.limit("10/minute")
def create_checkout(
    request: Request,
    body: schemas.CheckoutCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")

    item_ids = [i.item_id for i in body.items]
    if len(set(item_ids)) != len(item_ids):
        raise HTTPException(status_code=400, detail="Duplicate items in cart")

    qty_by_item_id = {i.item_id: i.quantity for i in body.items}
    note_by_item_id = {i.item_id: i.note for i in body.items}

    # Computed before any row locks are taken — pure in-process math, and
    # failing fast on an out-of-range location means we never hold item locks
    # for a checkout that was always going to be rejected.
    delivery_fee = _calculate_delivery_fee(body.delivery_lat, body.delivery_lng, body.payment_method)

    try:
        now = datetime.utcnow()

        _sweep_expired_checkouts_for_items(db, item_ids, now)

        # Lock every requested item row for the life of this transaction so two
        # concurrent checkouts can never together reserve more than its live stock.
        # Order by id so overlapping carts always acquire locks in the same
        # sequence, avoiding a Postgres deadlock under concurrent checkouts.
        items = (
            db.query(models.Item)
            .filter(models.Item.id.in_(item_ids))
            .order_by(models.Item.id)
            .with_for_update()
            .all()
        )
        items_by_id = {i.id: i for i in items}

        shortfalls = []
        for item_id in item_ids:
            item = items_by_id.get(item_id)
            requested = qty_by_item_id[item_id]
            available = item.quantity if item else 0
            if available < requested:
                shortfalls.append({"item_id": item_id, "requested": requested, "available": available})

        if shortfalls:
            raise HTTPException(
                status_code=409,
                detail={"message": "Some items don't have enough stock left", "items": shortfalls},
            )

        sold_out = False
        for item_id in item_ids:
            item = items_by_id[item_id]
            item.quantity -= qty_by_item_id[item_id]
            if item.quantity == 0:
                item.status = "reserved"
                sold_out = True
            # else: still some stock left — stays "available" for other buyers
            cache.item_invalidate(item.id)
        if sold_out:
            # A reserved/sold item must stop appearing in feed/search
            # immediately, not whenever FEED_TTL/SEARCH_TTL next expires —
            # unlike an ordinary partial-stock checkout, which doesn't need
            # the wider caches busted since the item is still browsable.
            cache.feed_invalidate_all()
            cache.search_invalidate_all()

        by_vendor: dict = {}
        for item_id in item_ids:
            item = items_by_id[item_id]
            by_vendor.setdefault(item.vendor_id, []).append(item)

        subtotal = sum(item.price * qty_by_item_id[item.id] for item in items_by_id.values())
        total_amount = subtotal + delivery_fee

        checkout = models.Checkout(
            buyer_id=current_user.id,
            delivery_name=body.delivery_name,
            delivery_phone=body.delivery_phone,
            delivery_address=body.delivery_address,
            delivery_lat=body.delivery_lat,
            delivery_lng=body.delivery_lng,
            delivery_day=next_delivery_day(now),
            subtotal=subtotal,
            delivery_fee=delivery_fee,
            total_amount=total_amount,
            currency="UGX",
            status="pending",
            payment_method=body.payment_method,
        )
        db.add(checkout)
        db.flush()

        for vendor_id, vendor_items in by_vendor.items():
            vendor_subtotal = sum(i.price * qty_by_item_id[i.id] for i in vendor_items)
            commission_rate = (
                settings.VENDOR_PREMIUM_COMMISSION_RATE if vendor_premium.is_vendor_premium(db, vendor_id)
                else settings.VENDOR_COMMISSION_RATE
            )
            commission = round(vendor_subtotal * commission_rate, 2)
            order = models.Order(
                checkout_id=checkout.id,
                vendor_id=vendor_id,
                subtotal=vendor_subtotal,
                commission_amount=commission,
                vendor_payout_amount=vendor_subtotal - commission,
                status="pending",
            )
            db.add(order)
            db.flush()
            for item in vendor_items:
                db.add(models.OrderItem(
                    order_id=order.id,
                    item_id=item.id,
                    quantity=qty_by_item_id[item.id],
                    price_at_purchase=item.price,
                    item_name_snapshot=item.name,
                    note=note_by_item_id.get(item.id),
                ))

        # Stays "pending" regardless of payment_method here, mirroring mobile
        # money: the buyer still gets the review screen and an explicit final
        # action before the order is committed (POST .../confirm-cod for cash
        # on delivery, vs .../pay for mobile money) — see create_checkout's
        # sibling endpoints below. Reservation-expiry sweeps already handle a
        # cash-on-delivery checkout abandoned at the review screen the same
        # way they handle an abandoned mobile money one.
        db.commit()
        db.refresh(checkout)
        logger.info(f"Checkout {checkout.id} created for user {current_user.id}, total {total_amount}")
        return serialize_checkout(checkout)

    except Exception as e:
        db.rollback()
        logger.error(f"Checkout creation failed: {str(e)}", exc_info=True)
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Server error during checkout: {str(e)}")

@app.get("/checkout/{checkout_id}", response_model=schemas.CheckoutOut)
def get_checkout(checkout_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    checkout = db.query(models.Checkout).filter(models.Checkout.id == checkout_id).first()
    if not checkout:
        raise HTTPException(status_code=404, detail="Checkout not found")
    if checkout.buyer_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your checkout")

    # Fall back to an active re-verify if still pending — covers providers/environments
    # where the webhook hasn't arrived yet (e.g. no public URL registered locally).
    payment = checkout.payment
    if checkout.status == "pending" and payment and payment.provider_tx_id:
        try:
            provider = payments.get_provider(payment.provider)
            verify_result = provider.verify(payment.tx_ref, payment.provider_tx_id)
            _finalize_payment(db, payment, verify_result.status, verify_result.failure_reason)
            db.commit()
            db.refresh(checkout)
        except Exception as e:
            logger.warning(f"Active re-verify failed for checkout {checkout.id}: {str(e)}")

    # If a genuinely in-flight payment didn't resolve it above and the
    # reservation window has since passed, reclaim it here too — otherwise a
    # buyer polling their own abandoned checkout would see "pending" forever.
    now = datetime.utcnow()
    if checkout.status == "pending" and checkout.created_at + timedelta(minutes=settings.CHECKOUT_RESERVATION_MINUTES) < now:
        _reclaim_expired_checkout(db, checkout, now)
        db.commit()
        db.refresh(checkout)

    return serialize_checkout(checkout)

@app.post("/checkout/{checkout_id}/cancel")
def cancel_checkout(checkout_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """Best-effort release of a still-pending checkout's held stock, fired by
    the frontend when a buyer leaves the confirm step without paying. Purely
    an early-release optimization — idempotent, and safe to skip or double-fire
    (the reservation-expiry sweep reclaims the same stock later regardless)."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    checkout = db.query(models.Checkout).filter(models.Checkout.id == checkout_id).with_for_update().first()
    if not checkout:
        raise HTTPException(status_code=404, detail="Checkout not found")
    if checkout.buyer_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your checkout")
    if checkout.status == "pending":
        _release_checkout(db, checkout, datetime.utcnow(), "cancelled")
        db.commit()
    return {"status": "ok"}

@app.get("/orders", response_model=List[schemas.CheckoutOut])
def list_my_orders(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    checkouts = (
        db.query(models.Checkout)
        .filter(models.Checkout.buyer_id == current_user.id, models.Checkout.status == "paid")
        .order_by(models.Checkout.created_at.desc())
        .all()
    )
    return [serialize_checkout(c) for c in checkouts]

def _recompute_item_status(db: Session, item: models.Item, now: datetime) -> None:
    """Item.status is a derived display label, not independent state: available
    whenever there's live stock; otherwise reserved iff some other still-live
    pending checkout holds a claim on it, else sold."""
    if item.quantity > 0:
        item.status = "available"
    else:
        still_pending = (
            db.query(models.OrderItem)
            .join(models.Order, models.OrderItem.order_id == models.Order.id)
            .join(models.Checkout, models.Order.checkout_id == models.Checkout.id)
            .filter(
                models.OrderItem.item_id == item.id,
                models.Checkout.status == "pending",
                models.Checkout.created_at >= now - timedelta(minutes=settings.CHECKOUT_RESERVATION_MINUTES),
            )
            .first()
        )
        item.status = "reserved" if still_pending else "sold"
    # GET /items/{id} caches quantity/status for up to an hour (cache.py's
    # ITEM_TTL) — every quantity/status change must invalidate it, or buyers
    # (and this cart's own re-validation pass) keep seeing stale availability.
    cache.item_invalidate(item.id)

def _adjust_item_stock(db: Session, item: models.Item, delta: int, now: datetime) -> None:
    """Restores (or, in principle, further reduces) live stock and keeps
    `status` consistent. Callers must flip the owning checkout/order to their
    terminal status BEFORE calling this, so _recompute_item_status's
    still-pending check doesn't see the very checkout being resolved."""
    item.quantity = max(item.quantity + delta, 0)
    _recompute_item_status(db, item, now)

@app.post("/checkout/{checkout_id}/pay", response_model=schemas.PaymentInitiateResponse)
@limiter.limit("10/minute")
def initiate_payment(
    request: Request,
    checkout_id: int,
    body: schemas.PaymentInitiateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")

    checkout = db.query(models.Checkout).filter(models.Checkout.id == checkout_id).first()
    if not checkout:
        raise HTTPException(status_code=404, detail="Checkout not found")
    if checkout.buyer_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your checkout")
    if checkout.payment_method != "mobile_money":
        raise HTTPException(status_code=409, detail="This order is cash on delivery — confirm it instead of paying online.")
    if checkout.status != "pending":
        raise HTTPException(status_code=409, detail=f"Checkout is already {checkout.status}")

    now = datetime.utcnow()
    if checkout.created_at + timedelta(minutes=settings.CHECKOUT_RESERVATION_MINUTES) < now:
        _reclaim_expired_checkout(db, checkout, now)
        db.commit()
        raise HTTPException(status_code=409, detail="Your reservation window expired — please try again")

    redirect_url = f"{settings.FRONTEND_BASE_URL}/checkout/complete?checkout_id={checkout.id}"

    # Cooldown guard: don't fire a second real payment-provider transaction
    # (e.g. a second mobile-money prompt) for a rapid double-click or
    # browser-back-button retry — reuse the in-flight attempt instead. A
    # genuine retry after the cooldown elapses still goes through below.
    existing_payment = db.query(models.Payment).filter(models.Payment.checkout_id == checkout.id).first()
    if existing_payment and existing_payment.status == "pending" and now - existing_payment.updated_at < timedelta(seconds=30):
        return schemas.PaymentInitiateResponse(redirect_url=redirect_url, tx_ref=existing_payment.tx_ref)

    tx_ref = f"THR-{checkout.id}-{uuid.uuid4().hex[:10]}"

    try:
        provider = payments.get_provider(body.provider)
        result = provider.initiate(
            tx_ref=tx_ref,
            amount=checkout.total_amount,
            currency=checkout.currency,
            customer_email=current_user.email,
            customer_name=checkout.delivery_name,
            customer_phone=checkout.delivery_phone,
            redirect_url=redirect_url,
        )
    except Exception as e:
        logger.error(f"Payment initiation failed for checkout {checkout.id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=502, detail="Could not reach payment provider, please try again")

    # One Payment row per checkout — replaces any stale prior attempt (e.g. buyer picked
    # one provider, backed out, retried with the other) instead of violating the unique constraint.
    if existing_payment:
        existing_payment.provider = body.provider
        existing_payment.tx_ref = tx_ref
        existing_payment.provider_tx_id = result.provider_ref
        existing_payment.status = "pending"
        existing_payment.amount = checkout.total_amount
        existing_payment.currency = checkout.currency
    else:
        db.add(models.Payment(
            checkout_id=checkout.id,
            provider=body.provider,
            tx_ref=tx_ref,
            provider_tx_id=result.provider_ref,
            status="pending",
            amount=checkout.total_amount,
            currency=checkout.currency,
        ))
    db.commit()

    return schemas.PaymentInitiateResponse(redirect_url=result.redirect_url, tx_ref=tx_ref)

@app.post("/checkout/{checkout_id}/confirm-cod", response_model=schemas.CheckoutOut)
@limiter.limit("10/minute")
def confirm_cash_on_delivery(
    request: Request,
    checkout_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """Cash-on-delivery's equivalent of POST .../pay: no payment provider is
    involved, so this just commits the reserved checkout straight to "paid" —
    same terminal bookkeeping as a successful mobile money payment."""
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required")

    checkout = db.query(models.Checkout).filter(models.Checkout.id == checkout_id).with_for_update().first()
    if not checkout:
        raise HTTPException(status_code=404, detail="Checkout not found")
    if checkout.buyer_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not your checkout")
    if checkout.payment_method != "cash_on_delivery":
        raise HTTPException(status_code=409, detail="This order requires online payment — use the pay endpoint instead.")
    if checkout.status != "pending":
        raise HTTPException(status_code=409, detail=f"Checkout is already {checkout.status}")

    now = datetime.utcnow()
    if checkout.created_at + timedelta(minutes=settings.CHECKOUT_RESERVATION_MINUTES) < now:
        _reclaim_expired_checkout(db, checkout, now)
        db.commit()
        raise HTTPException(status_code=409, detail="Your reservation window expired — please try again")

    _mark_checkout_paid(db, checkout, now)
    db.commit()
    db.refresh(checkout)
    return serialize_checkout(checkout)

def _mark_checkout_paid(db: Session, checkout: models.Checkout, now: datetime) -> None:
    """Terminal-success bookkeeping shared by both payment methods: a mobile
    money checkout reaching here via _finalize_payment, or a cash-on-delivery
    checkout that's "paid" (in the sense of confirmed, not collected) the
    moment it's created in create_checkout — either way the same stock/order
    status recompute and confirmation SMS apply."""
    checkout.status = "paid"
    for order in checkout.orders:
        order.status = "paid"
    # Vendor wallet crediting happens on delivery confirmation, not here
    # — see update_admin_order_status(). Stock was already decremented at
    # checkout-creation; the sale is now final, so just recompute status
    # (may still be "reserved" if another concurrent checkout holds the
    # rest of this item's stock).
    for order in checkout.orders:
        for oi in order.items:
            item = db.query(models.Item).filter(models.Item.id == oi.item_id).with_for_update().first()
            if item:
                _recompute_item_status(db, item, now)
    sms.send_sms(checkout.delivery_phone, sms.order_confirmed_buyer_message(checkout))
    for order in checkout.orders:
        sms.send_sms(order.vendor.whatsapp if order.vendor else None, sms.order_confirmed_vendor_message(order))

def _finalize_payment(db: Session, payment: models.Payment, status: str, failure_reason: Optional[str] = None) -> None:
    """Idempotent: a payment already in a terminal state is left untouched, so
    replayed/duplicate webhook deliveries are safe no-ops."""
    if payment.status in ("successful", "failed"):
        return
    now = datetime.utcnow()
    checkout = payment.checkout
    if checkout.status != "pending":
        # Checkout was already resolved via another path (most commonly:
        # it expired and its stock was reclaimed/resold before this — possibly
        # delayed — webhook arrived). Must not resurrect it into "paid": that
        # would double-count stock already given to someone else and create a
        # duplicate VendorPayout. The buyer's payment may have genuinely gone
        # through on the provider's side in this case — that isn't recoverable
        # here and needs manual reconciliation (refund or re-supply).
        logger.warning(f"Ignoring '{status}' resolution for checkout {checkout.id}: already {checkout.status}")
        return
    if status == "successful":
        payment.status = "successful"
        _mark_checkout_paid(db, checkout, now)
    elif status == "failed":
        payment.status = "failed"
        payment.failure_reason = failure_reason
        checkout.status = "failed"
        for order in checkout.orders:
            order.status = "cancelled"
        restocked = False
        for order in checkout.orders:
            for oi in order.items:
                item = db.query(models.Item).filter(models.Item.id == oi.item_id).with_for_update().first()
                if item:
                    was_sold_out = item.quantity == 0
                    _adjust_item_stock(db, item, +oi.quantity, now)
                    if was_sold_out and item.quantity > 0:
                        restocked = True
        if restocked:
            # Same reasoning as _release_checkout — an item coming back from
            # sold-out needs the feed/search caches busted right away.
            cache.feed_invalidate_all()
            cache.search_invalidate_all()
    # "pending" — leave everything as-is; a later webhook delivery will resolve it.

def _run_reconciliation_sweep() -> None:
    """Run periodically so checkout/subscription resolution doesn't depend on
    either the buyer's browser still being open or a webhook ever arriving:

    1. Proactively expire any pending checkout past its reservation window,
       regardless of whether any request has touched it since — the lazy
       reclaim sweeps elsewhere only fire when someone happens to hit a
       relevant endpoint, which nothing guarantees for a truly abandoned cart.
    2. Reconcile still-live pending payments directly against the provider.
       Nylon Pay's own docs: "treat webhooks as the fast path, not the only
       path... reconcile anything you have not heard about with getStatus()."
       The confirmation page only polls for ~60s; a real mobile-money prompt
       can take much longer, so this is what catches it after the buyer's
       browser has stopped watching.
    3. Same idea for vendor premium-upgrade payments (VendorSubscription):
       reconcile still-recent pending ones against the provider, and
       proactively fail any that have gone stale past the window — so
       GET /vendor/me/subscription never has to live-verify an old abandoned
       attempt on every page load.
    """
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        cutoff = now - timedelta(minutes=settings.CHECKOUT_RESERVATION_MINUTES)

        stale = (
            db.query(models.Checkout)
            .filter(models.Checkout.status == "pending", models.Checkout.created_at < cutoff)
            .all()
        )
        for checkout in stale:
            locked = db.query(models.Checkout).filter(models.Checkout.id == checkout.id).with_for_update().first()
            if locked and locked.status == "pending":
                _release_checkout(db, locked, now, "expired")
                db.commit()

        pending_payments = (
            db.query(models.Payment)
            .join(models.Checkout, models.Payment.checkout_id == models.Checkout.id)
            .filter(
                models.Payment.status == "pending",
                models.Payment.provider_tx_id.isnot(None),
                models.Checkout.status == "pending",
                models.Checkout.created_at >= cutoff,
            )
            .all()
        )
        for payment in pending_payments:
            try:
                provider = payments.get_provider(payment.provider)
                verify_result = provider.verify(payment.tx_ref, payment.provider_tx_id)
                _finalize_payment(db, payment, verify_result.status, verify_result.failure_reason)
                db.commit()
            except Exception as e:
                db.rollback()
                logger.warning(f"Reconciliation verify failed for payment {payment.id}: {str(e)}")

        # Same two-pass treatment for vendor premium-upgrade payments, so a
        # vendor who abandons a Nylon Pay prompt doesn't leave a pending row
        # that GET /vendor/me/subscription would otherwise have to live-verify
        # forever (see VENDOR_SUBSCRIPTION_PENDING_WINDOW_MINUTES there).
        subscription_cutoff = now - timedelta(minutes=settings.VENDOR_SUBSCRIPTION_PENDING_WINDOW_MINUTES)

        pending_subscriptions = (
            db.query(models.VendorSubscription)
            .filter(
                models.VendorSubscription.status == "pending",
                models.VendorSubscription.provider_tx_id.isnot(None),
                models.VendorSubscription.created_at >= subscription_cutoff,
            )
            .all()
        )
        for subscription in pending_subscriptions:
            try:
                provider = payments.get_provider(subscription.provider)
                verify_result = provider.verify(subscription.tx_ref, subscription.provider_tx_id)
                changed_ids = vendor_premium.finalize_subscription_payment(db, subscription, verify_result.status, verify_result.failure_reason)
                for item_id in changed_ids:
                    cache.item_invalidate(item_id)
                if changed_ids:
                    cache.feed_invalidate_all()
                    cache.search_invalidate_all()
            except Exception as e:
                db.rollback()
                logger.warning(f"Reconciliation verify failed for vendor subscription {subscription.id}: {str(e)}")

        stale_subscriptions = (
            db.query(models.VendorSubscription)
            .filter(
                models.VendorSubscription.status == "pending",
                models.VendorSubscription.created_at < subscription_cutoff,
            )
            .all()
        )
        for subscription in stale_subscriptions:
            locked = (
                db.query(models.VendorSubscription)
                .filter(models.VendorSubscription.id == subscription.id)
                .with_for_update()
                .first()
            )
            if locked and locked.status == "pending":
                vendor_premium.finalize_subscription_payment(db, locked, "failed", "Payment timed out waiting for confirmation")

        # Withdrawals left "processing" (on_hold/pending/ambiguous at Nylon Pay —
        # see _attempt_withdrawal_payout) never resolve on their own; this is the
        # only place that ever moves them out of that state. Never reverse the
        # debit or mark "failed" here on anything but a confirmed terminal
        # answer from the provider — that's exactly the ambiguity that caused
        # the double-payout incident this replaces.
        processing_withdrawals = (
            db.query(models.VendorWithdrawal)
            .filter(models.VendorWithdrawal.status == "processing", models.VendorWithdrawal.provider_ref.isnot(None))
            .all()
        )
        for withdrawal in processing_withdrawals:
            try:
                locked = (
                    db.query(models.VendorWithdrawal)
                    .filter(models.VendorWithdrawal.id == withdrawal.id)
                    .with_for_update()
                    .first()
                )
                if not locked or locked.status != "processing":
                    continue
                provider = payments.get_provider(locked.provider)
                verify_result = provider.verify(f"WITHDRAWAL-{locked.id}", locked.provider_ref)
                if verify_result.status == "successful":
                    vendor = db.query(models.Vendor).filter(models.Vendor.id == locked.vendor_id).first()
                    locked.status = "paid"
                    locked.reviewed_at = datetime.utcnow()
                    db.commit()
                    sms.send_sms(locked.destination_phone, sms.withdrawal_paid_message(locked, vendor.name if vendor else "there"))
                elif verify_result.status == "failed":
                    locked.status = "failed"
                    locked.failure_reason = verify_result.failure_reason
                    locked.reviewed_at = datetime.utcnow()
                    _reverse_withdrawal(db, locked, "failed")
                    db.commit()
                # else still pending/on_hold — leave as "processing", nothing to do yet.
            except Exception as e:
                db.rollback()
                logger.warning(f"Reconciliation verify failed for withdrawal {withdrawal.id}: {str(e)}")
    except Exception as e:
        logger.error(f"Reconciliation sweep failed: {str(e)}", exc_info=True)
    finally:
        db.close()

async def _reconciliation_loop():
    while True:
        await asyncio.to_thread(_run_reconciliation_sweep)
        await asyncio.sleep(settings.RECONCILIATION_INTERVAL_SECONDS)

@app.on_event("startup")
async def start_reconciliation_loop():
    asyncio.create_task(_reconciliation_loop())

def _run_premium_expiry_reminder_sweep() -> None:
    """Texts a premium vendor once, the first time their subscription enters
    the PREMIUM_EXPIRY_REMINDER_DAYS_BEFORE window before expires_at — not a
    recurring nag for the rest of that window (see expiry_reminder_sent_at).

    Candidate rows are found with a plain scan over VendorSubscription, but a
    candidate can be stale: a vendor who already renewed ahead of expiry has
    that renewal stacked onto a *newer* row (see
    vendor_premium.finalize_subscription_payment), leaving this older row's
    own expires_at untouched even though it no longer governs the vendor's
    actual premium status. Re-verifying each candidate against
    get_active_subscription() (the single source of truth also used by
    is_vendor_premium()) before sending avoids warning an already-renewed
    vendor that they're about to lose access they're not actually about to lose.
    """
    db = SessionLocal()
    try:
        now = datetime.utcnow()
        window_end = now + timedelta(days=settings.PREMIUM_EXPIRY_REMINDER_DAYS_BEFORE)
        candidates = (
            db.query(models.VendorSubscription)
            .filter(
                models.VendorSubscription.status == "successful",
                models.VendorSubscription.expiry_reminder_sent_at.is_(None),
                models.VendorSubscription.expires_at.isnot(None),
                models.VendorSubscription.expires_at > now,
                models.VendorSubscription.expires_at <= window_end,
            )
            .all()
        )
        for sub in candidates:
            active = vendor_premium.get_active_subscription(db, sub.vendor_id)
            if not active or active.id != sub.id:
                # Superseded by a later renewal — nothing to warn about, just
                # stop rechecking this row on every future sweep.
                sub.expiry_reminder_sent_at = now
                continue
            vendor = db.query(models.Vendor).filter(models.Vendor.id == sub.vendor_id).first()
            if not vendor:
                sub.expiry_reminder_sent_at = now
                continue
            days_left = max(0, (active.expires_at - now).days)
            link = f"{settings.FRONTEND_BASE_URL}/vendor/{quote(vendor.name)}?tab=subscription"
            try:
                sms.send_sms(vendor.whatsapp, sms.premium_expiry_reminder_message(vendor.name, days_left, link))
            finally:
                # Mark sent regardless of send_sms's own outcome — send_sms is
                # already best-effort/non-blocking and never raises (see its
                # docstring), so reaching here means a send was attempted.
                sub.expiry_reminder_sent_at = now
        if candidates:
            db.commit()
    except Exception as e:
        logger.error(f"Premium expiry reminder sweep failed: {str(e)}", exc_info=True)
    finally:
        db.close()

async def _premium_expiry_reminder_loop():
    while True:
        await asyncio.to_thread(_run_premium_expiry_reminder_sweep)
        await asyncio.sleep(settings.PREMIUM_EXPIRY_REMINDER_INTERVAL_SECONDS)

@app.on_event("startup")
async def start_premium_expiry_reminder_loop():
    asyncio.create_task(_premium_expiry_reminder_loop())

# East Africa Time — Uganda has no DST, so a fixed offset is all that's needed.
EAT = timezone(timedelta(hours=3))
_VENDOR_DIGEST_LAST_RUN_KEY = "last_vendor_digest_run_date"

def _run_vendor_follow_digest_sweep() -> None:
    """Once a day (gated by VENDOR_DIGEST_HOUR_LOCAL, checked every
    VENDOR_DIGEST_SWEEP_INTERVAL_SECONDS — see _vendor_follow_digest_loop),
    notifies followers of any vendor who uploaded items in the last 24h.

    The "has today's digest already run" marker is persisted in AppSetting
    rather than kept in memory, so a redeploy/restart never double-fires or
    skips a day.
    """
    db = SessionLocal()
    try:
        now_local = datetime.now(EAT)
        if now_local.hour < settings.VENDOR_DIGEST_HOUR_LOCAL:
            return
        today_str = now_local.date().isoformat()
        marker = db.query(models.AppSetting).filter(models.AppSetting.key == _VENDOR_DIGEST_LAST_RUN_KEY).first()
        if marker and marker.value_str == today_str:
            return

        cutoff = datetime.utcnow() - timedelta(hours=24)
        new_items = (
            db.query(models.Item.vendor_id, func.count(models.Item.id).label("n"))
            .filter(models.Item.vendor_id.isnot(None), models.Item.created_at >= cutoff)
            .group_by(models.Item.vendor_id)
            .all()
        )
        for vendor_id, n in new_items:
            vendor = db.query(models.Vendor).filter(models.Vendor.id == vendor_id).first()
            if not vendor:
                continue
            followers = db.query(models.VendorFollow).filter(models.VendorFollow.vendor_id == vendor_id).all()
            if not followers:
                continue
            message = f"{vendor.name} added {n} new item{'s' if n != 1 else ''}"
            for follow in followers:
                db.add(models.Notification(user_id=follow.user_id, vendor_id=vendor_id, message=message))
                for push_token in db.query(models.PushToken).filter(models.PushToken.user_id == follow.user_id).all():
                    push.send_push(push_token.token, "Thrifter", message)

        if marker:
            marker.value_str = today_str
        else:
            db.add(models.AppSetting(key=_VENDOR_DIGEST_LAST_RUN_KEY, value_str=today_str))
        db.commit()
    except Exception as e:
        logger.error(f"Vendor follow digest sweep failed: {str(e)}", exc_info=True)
    finally:
        db.close()

async def _vendor_follow_digest_loop():
    while True:
        await asyncio.to_thread(_run_vendor_follow_digest_sweep)
        await asyncio.sleep(settings.VENDOR_DIGEST_SWEEP_INTERVAL_SECONDS)

@app.on_event("startup")
async def start_vendor_follow_digest_loop():
    asyncio.create_task(_vendor_follow_digest_loop())

@app.post("/webhooks/nylonpay")
async def nylonpay_webhook(request: Request, db: Session = Depends(get_db)):
    raw_body = await request.body()
    try:
        json_body = json.loads(raw_body or b"{}")
    except json.JSONDecodeError:
        json_body = {}
    headers = dict(request.headers)

    provider = payments.get_provider("nylon")
    # Signature is verified against the exact raw bytes Nylon Pay signed, so the
    # raw body is threaded through alongside the parsed dict rather than re-serialized.
    result = provider.parse_webhook(headers, {"_raw_body": raw_body, **json_body})

    event = models.WebhookEvent(
        provider="nylon",
        tx_ref=result.tx_ref,
        provider_event_id=result.provider_tx_id,
        payload=json.dumps(json_body, default=str),
        signature_valid=result.valid,
        processed=False,
    )
    db.add(event)
    db.commit()

    if not result.valid:
        logger.warning(f"Nylon Pay webhook with invalid signature (tx_ref={result.tx_ref})")
        raise HTTPException(status_code=401, detail="Invalid signature")

    if not result.tx_ref:
        return {"status": "ignored"}

    # Nylon Pay's payload only echoes back the UUID `reference` we minted in
    # initiate() (parsed into result.tx_ref by parse_webhook), which we stored as
    # provider_tx_id — not our internal tx_ref — so look it up by that field.
    payment = db.query(models.Payment).filter(models.Payment.provider_tx_id == result.tx_ref).first()
    if payment:
        try:
            if not payment.provider_tx_id and result.provider_tx_id:
                payment.provider_tx_id = result.provider_tx_id
            _finalize_payment(db, payment, result.status, result.failure_reason)
            event.processed = True
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Failed processing Nylon Pay webhook for tx_ref={result.tx_ref}: {str(e)}", exc_info=True)
            raise HTTPException(status_code=500, detail="Webhook processing failed")
        return {"status": "ok"}

    subscription = db.query(models.VendorSubscription).filter(models.VendorSubscription.provider_tx_id == result.tx_ref).first()
    if subscription:
        try:
            if not subscription.provider_tx_id and result.provider_tx_id:
                subscription.provider_tx_id = result.provider_tx_id
            changed_ids = vendor_premium.finalize_subscription_payment(db, subscription, result.status, result.failure_reason)
            for item_id in changed_ids:
                cache.item_invalidate(item_id)
            if changed_ids:
                cache.feed_invalidate_all()
                cache.search_invalidate_all()
            if subscription.status == "successful":
                for u in db.query(models.User).filter(models.User.vendor_id == subscription.vendor_id).all():
                    cache.user_invalidate(u.id)
            event.processed = True
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Failed processing Nylon Pay subscription webhook for tx_ref={result.tx_ref}: {str(e)}", exc_info=True)
            raise HTTPException(status_code=500, detail="Webhook processing failed")
        return {"status": "ok"}

    logger.warning(f"Nylon Pay webhook for unknown reference={result.tx_ref}")
    return {"status": "ignored"}

# ---------------------------------------------------------------------------
# Vendor premium tier
# ---------------------------------------------------------------------------

@app.get("/vendor/me/subscription", response_model=schemas.VendorSubscriptionStatus)
def get_vendor_subscription(db: Session = Depends(get_db), current_user: models.User = Depends(require_vendor)):
    vendor = db.query(models.Vendor).filter(models.Vendor.id == current_user.vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    latest_pending = (
        db.query(models.VendorSubscription)
        .filter(models.VendorSubscription.vendor_id == vendor.id, models.VendorSubscription.status == "pending")
        .order_by(models.VendorSubscription.id.desc())
        .first()
    )
    # Active re-verify if the latest attempt is still pending AND recent —
    # mirrors GET /checkout/{id}'s fallback for environments where the webhook
    # hasn't arrived yet (e.g. no public URL registered locally). Bounded by
    # age so a long-abandoned pending row (which the background reconciliation
    # sweep will eventually expire anyway — see _run_reconciliation_sweep)
    # doesn't force a slow live Nylon Pay call on every single page load.
    pending_cutoff = datetime.utcnow() - timedelta(minutes=settings.VENDOR_SUBSCRIPTION_PENDING_WINDOW_MINUTES)
    if latest_pending and latest_pending.provider_tx_id and latest_pending.created_at >= pending_cutoff:
        try:
            provider = payments.get_provider(latest_pending.provider)
            verify_result = provider.verify(latest_pending.tx_ref, latest_pending.provider_tx_id)
            changed_ids = vendor_premium.finalize_subscription_payment(db, latest_pending, verify_result.status, verify_result.failure_reason)
            for item_id in changed_ids:
                cache.item_invalidate(item_id)
            if changed_ids:
                cache.feed_invalidate_all()
                cache.search_invalidate_all()
        except Exception as e:
            logger.warning(f"Active re-verify failed for vendor subscription {latest_pending.id}: {str(e)}")

    vendor_premium.sync_vendor_item_visibility(db, vendor)

    active_count = db.query(func.count(models.Item.id)).filter(
        models.Item.vendor_id == vendor.id,
        models.Item.is_hidden == False,
        models.Item.status != "sold",
    ).scalar()
    hidden_count = db.query(func.count(models.Item.id)).filter(
        models.Item.vendor_id == vendor.id,
        models.Item.is_hidden == True,
    ).scalar()

    # get_active_subscription (not latest_pending) is the source of truth for
    # is_premium/expires_at — a newer pending/failed attempt must never shadow
    # an older still-active successful subscription.
    active_subscription = vendor_premium.get_active_subscription(db, vendor.id)

    # Separate from latest_pending (which only ever holds a "pending" row) —
    # this is the most recent attempt of any status, so a vendor reloading the
    # page after a failed charge (not just one resolved by the re-verify
    # above) still sees why it failed instead of a bare "try again".
    latest_attempt = (
        db.query(models.VendorSubscription)
        .filter(models.VendorSubscription.vendor_id == vendor.id)
        .order_by(models.VendorSubscription.id.desc())
        .first()
    )
    last_failure_reason = (
        latest_attempt.failure_reason
        if latest_attempt and latest_attempt.status == "failed" and not active_subscription
        else None
    )

    return schemas.VendorSubscriptionStatus(
        is_premium=active_subscription is not None,
        expires_at=active_subscription.expires_at if active_subscription else None,
        active_item_count=active_count,
        hidden_item_count=hidden_count,
        free_item_limit=settings.VENDOR_FREE_ITEM_LIMIT,
        price_ugx=settings.VENDOR_PREMIUM_PRICE_UGX,
        commission_rate=settings.VENDOR_COMMISSION_RATE,
        premium_commission_rate=settings.VENDOR_PREMIUM_COMMISSION_RATE,
        currency="UGX",
        # Re-read after the reverify above, which may have just resolved it.
        pending_payment=(latest_pending.status == "pending") if latest_pending else False,
        last_failure_reason=last_failure_reason,
        vendor_whatsapp=vendor.whatsapp,
    )

@app.post("/vendor/subscription/checkout", response_model=schemas.PaymentInitiateResponse)
@limiter.limit("10/minute")
def initiate_vendor_subscription(
    request: Request,
    body: schemas.PaymentInitiateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_vendor),
):
    # Locked for the same reason as POST /upload: without it, two
    # near-simultaneous clicks (or a retried request) can each pass the
    # "no pending/active subscription" checks below before either commits,
    # minting two real payment-provider charges for the same upgrade.
    vendor = db.query(models.Vendor).filter(models.Vendor.id == current_user.vendor_id).with_for_update().first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    # Being premium already is deliberately NOT blocked here — a vendor can
    # pay for an extra month ahead of their current expiry, and
    # finalize_subscription_payment stacks the new period onto whatever time
    # is already remaining rather than wasting it. Only an ambiguous in-flight
    # payment (checked below) is worth blocking, to avoid a real double charge.
    latest_pending = (
        db.query(models.VendorSubscription)
        .filter(models.VendorSubscription.vendor_id == vendor.id, models.VendorSubscription.status == "pending")
        .order_by(models.VendorSubscription.id.desc())
        .first()
    )
    if latest_pending:
        # Re-verify first — it may have already resolved (webhook lag, or the
        # vendor completed it and came straight back to try again) rather
        # than actually still being in flight.
        if latest_pending.provider_tx_id:
            try:
                verify_provider = payments.get_provider(latest_pending.provider)
                verify_result = verify_provider.verify(latest_pending.tx_ref, latest_pending.provider_tx_id)
                vendor_premium.finalize_subscription_payment(db, latest_pending, verify_result.status, verify_result.failure_reason)
            except Exception as e:
                logger.warning(f"Active re-verify failed while re-initiating vendor subscription {latest_pending.id}: {str(e)}")
        if latest_pending.status == "successful":
            raise HTTPException(status_code=409, detail={
                "message": "You already have an active Premium subscription.",
                "code": "already_premium",
            })
        if latest_pending.status == "pending":
            # Still genuinely unresolved — do NOT call the payment provider
            # again here, that's exactly what would mint a second real charge.
            raise HTTPException(status_code=409, detail={
                "message": "You already have a Premium payment in progress. Please finish it, or wait a moment and try again.",
                "code": "subscription_payment_pending",
            })
        # status == "failed" -> fall through, a fresh attempt is safe.

    # The number to actually charge for THIS attempt — provided fresh by the
    # vendor rather than reused from vendor.whatsapp (their stored business
    # contact, which isn't necessarily the mobile money line they're paying
    # from, and can't be corrected per-attempt if it's wrong).
    payment_phone = format_whatsapp_number(body.phone or "")
    if not payment_phone:
        raise HTTPException(status_code=400, detail="Please provide a valid mobile money phone number to pay with")

    tx_ref = f"PREM-{vendor.id}-{uuid.uuid4().hex[:10]}"
    redirect_url = f"{settings.FRONTEND_BASE_URL}/vendor/{quote(vendor.name)}?subscription=complete"

    try:
        provider = payments.get_provider(body.provider)
        result = provider.initiate(
            tx_ref=tx_ref,
            amount=settings.VENDOR_PREMIUM_PRICE_UGX,
            currency="UGX",
            customer_email=current_user.email,
            customer_name=vendor.name,
            customer_phone=payment_phone,
            redirect_url=redirect_url,
        )
    except Exception as e:
        logger.error(f"Vendor subscription payment initiation failed for vendor {vendor.id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=502, detail="Could not reach payment provider, please try again")

    db.add(models.VendorSubscription(
        vendor_id=vendor.id,
        provider=body.provider,
        tx_ref=tx_ref,
        provider_tx_id=result.provider_ref,
        status="pending",
        amount=settings.VENDOR_PREMIUM_PRICE_UGX,
        currency="UGX",
        period_days=settings.VENDOR_PREMIUM_PERIOD_DAYS,
    ))
    db.commit()

    return schemas.PaymentInitiateResponse(redirect_url=result.redirect_url, tx_ref=tx_ref)

def _serialize_vendor_order(order: models.Order) -> schemas.VendorOrderOut:
    items = []
    for oi in order.items:
        image_path, _, fallback_url = _display_image(oi.item) if oi.item else (None, None, None)
        item_images = _serialize_item_images(oi.item) if oi.item else []
        items.append(schemas.OrderItemOut(
            id=oi.id, item_id=oi.item_id,
            item_name_snapshot=oi.item_name_snapshot,
            price_at_purchase=oi.price_at_purchase,
            quantity=oi.quantity,
            image_path=image_path,
            fallback_url=fallback_url,
            images=item_images,
            note=oi.note,
            cancel_reason=oi.cancel_reason,
            cancel_note=oi.cancel_note,
            cancelled_at=oi.cancelled_at,
        ))
    return schemas.VendorOrderOut(
        id=order.id,
        checkout_id=order.checkout_id,
        subtotal=order.subtotal,
        commission_amount=order.commission_amount,
        vendor_payout_amount=order.vendor_payout_amount,
        status=order.status,
        created_at=order.created_at,
        delivery_day=order.checkout.delivery_day,
        items=items,
    )

@app.get("/vendor/orders", response_model=List[schemas.VendorOrderOut])
def list_vendor_orders(db: Session = Depends(get_db), current_user: models.User = Depends(require_vendor)):
    orders = (
        db.query(models.Order)
        .options(
            joinedload(models.Order.checkout),
            joinedload(models.Order.items).joinedload(models.OrderItem.item).selectinload(models.Item.images),
        )
        .filter(models.Order.vendor_id == current_user.vendor_id, models.Order.status != "pending")
        .order_by(models.Order.created_at.desc())
        .all()
    )
    return [_serialize_vendor_order(order) for order in orders]

# ---------------------------------------------------------------------------
# Admin order fulfillment
# ---------------------------------------------------------------------------
# Record of the full transition chain: paid ("Order placed") -> picked_up
# ("On delivery"). "cancelled" is the one exit, reachable from paid or
# picked_up but never from delivered (see _cancel_order) — once it's out the
# door, that's a return/dispute, not a cancellation.
# "delivered" isn't reachable through this per-order transition at all — a
# checkout is delivered as a whole, all its vendors' orders at once, via
# POST /admin/checkouts/{checkout_id}/deliver (every order in one delivery
# trip reaches the buyer together, so there's no such thing as delivering
# one vendor's slice of a checkout on its own).
_ADMIN_ORDER_STATUS_TRANSITIONS = {
    "paid": {"picked_up", "cancelled"},
    "picked_up": {"cancelled"},
}

CANCEL_REASONS = {"item_unavailable", "buyer_requested", "delivery_issue", "vendor_unable_to_fulfill", "other"}
# "item_unavailable" is deliberately excluded from whole-order cancellation —
# see _cancel_order's docstring. It's only valid on the per-item endpoint.
ORDER_LEVEL_CANCEL_REASONS = CANCEL_REASONS - {"item_unavailable"}

def _serialize_admin_order(order: models.Order) -> schemas.AdminOrderOut:
    items = []
    for oi in order.items:
        image_path, _, fallback_url = _display_image(oi.item) if oi.item else (None, None, None)
        item_images = _serialize_item_images(oi.item) if oi.item else []
        items.append(schemas.OrderItemOut(
            id=oi.id, item_id=oi.item_id,
            item_name_snapshot=oi.item_name_snapshot,
            price_at_purchase=oi.price_at_purchase,
            quantity=oi.quantity,
            image_path=image_path,
            fallback_url=fallback_url,
            images=item_images,
            note=oi.note,
            cancel_reason=oi.cancel_reason,
            cancel_note=oi.cancel_note,
            cancelled_at=oi.cancelled_at,
        ))
    checkout = order.checkout
    refund = order.refund
    return schemas.AdminOrderOut(
        id=order.id,
        checkout_id=order.checkout_id,
        vendor_id=order.vendor_id,
        vendor_name=order.vendor.name if order.vendor else None,
        vendor_whatsapp=order.vendor.whatsapp if order.vendor else None,
        vendor_location=order.vendor.location if order.vendor else None,
        delivery_name=checkout.delivery_name,
        delivery_phone=checkout.delivery_phone,
        delivery_address=checkout.delivery_address,
        subtotal=order.subtotal,
        commission_amount=order.commission_amount,
        vendor_payout_amount=order.vendor_payout_amount,
        status=order.status,
        payment_method=checkout.payment_method,
        created_at=order.created_at,
        delivery_day=checkout.delivery_day,
        delivery_fee=checkout.delivery_fee,
        checkout_total_amount=checkout.total_amount,
        items=items,
        cancel_reason=order.cancel_reason,
        cancel_note=order.cancel_note,
        cancelled_at=order.cancelled_at,
        refund=schemas.RefundOut(
            id=refund.id,
            amount=refund.amount,
            subtotal_refunded=refund.subtotal_refunded,
            delivery_fee_refunded=refund.delivery_fee_refunded,
            status=refund.status,
            failure_reason=refund.failure_reason,
        ) if refund else None,
    )

def _detach_order_history_or_409(db: Session, item: models.Item) -> None:
    """Clears item_id on every order_items row referencing this item so it can
    be deleted without losing order history — item_name_snapshot/price_at_purchase
    already carry the durable record (see OrderItem.item_id's model comment).
    Refuses if any referencing order is still awaiting fulfillment (paid/picked_up,
    i.e. not yet delivered/cancelled): the vendor/admin still needs the product
    photo to know what to pack, and that image is about to be destroyed."""
    in_flight = (
        db.query(models.OrderItem)
        .join(models.Order, models.OrderItem.order_id == models.Order.id)
        .filter(models.OrderItem.item_id == item.id, models.Order.status.in_(("paid", "picked_up")))
        .first()
    )
    if in_flight:
        raise HTTPException(
            status_code=409,
            detail="This item has an order awaiting fulfillment and can't be deleted until it's delivered or cancelled.",
        )
    for oi in db.query(models.OrderItem).filter(models.OrderItem.item_id == item.id).all():
        oi.item_id = None
    db.flush()

def _delete_item_assets_and_row(db: Session, item: models.Item) -> None:
    """Destroys an item's Cloudinary/R2 assets and its row. Caller is
    responsible for ensuring no order_items row still references it with a
    NOT NULL constraint (item_id is nullable + ON DELETE SET NULL, so any
    live references are cleared automatically)."""
    for img in (item.images or []):
        try:
            # Dual-written images have an asset in both stores — clean up each
            if img.cloudinary_public_id:
                cloudinary.uploader.destroy(img.cloudinary_public_id)
            if storage.is_r2_url(img.image_path):
                storage.delete_image(img.image_path)
        except Exception:
            pass
    try:
        if item.cloudinary_public_id:
            cloudinary.uploader.destroy(item.cloudinary_public_id)
        if storage.is_r2_url(item.image_path):
            storage.delete_image(item.image_path)
    except Exception:
        pass
    db.delete(item)

def _attempt_refund_payout(db: Session, refund: models.Refund) -> None:
    """Calls the payment provider to send the buyer their refund and updates
    refund.status/failure_reason/provider_ref accordingly. Shared by the
    initial cancellation and a later admin retry of a failed one.

    Deliberately binary (successful/failed only, no "processing" ambiguous
    state like _attempt_withdrawal_payout has) — the order cancellation this
    is called from must never be blocked on payment ambiguity, so every
    non-success outcome folds straight to "failed". This means a retry
    should only be used when the failure_reason indicates the original
    attempt was cleanly rejected (e.g. a provider-side outage/maintenance
    message) rather than a genuinely ambiguous outcome (timeout, "pending"
    from the provider) that might have actually gone through — retrying an
    ambiguous one risks paying the buyer twice. There's no automated
    distinction for this yet; an admin retrying a failed refund needs to
    use judgment same as reading the failure_reason tells them to."""
    tx_ref = f"REFUND-{refund.order_id}-{uuid.uuid4().hex[:10]}"
    provider_name = refund.provider or settings.DEFAULT_PAYMENT_PROVIDER
    refund.provider = provider_name
    try:
        provider = payments.get_provider(provider_name)
        result = provider.payout(
            tx_ref=tx_ref,
            amount=refund.amount,
            currency=refund.currency,
            destination_phone=refund.destination_phone,
            destination_name=refund.destination_name,
            description=f"Thrifter refund - order #{refund.order_id}",
        )
        if result.success:
            refund.status = "successful"
            refund.provider_ref = result.provider_ref
            refund.failure_reason = None
        else:
            refund.status = "failed"
            refund.failure_reason = result.failure_reason
            refund.provider_ref = result.provider_ref
    except Exception as e:
        logger.error(f"Refund payout failed for order {refund.order_id}: {str(e)}", exc_info=True)
        refund.status = "failed"
        refund.failure_reason = str(e)


def _finalize_order_cancellation(db: Session, order: models.Order, checkout: models.Checkout, reason: str, note: Optional[str], current_user: models.User, now: datetime) -> None:
    """Shared tail for flipping an order to "cancelled" — called either
    directly (_cancel_order, the whole order at once) or because the last of
    an order's items was just cancelled one at a time (_cancel_order_item).
    Recomputes the checkout's delivery-fee tier, and for a mobile money
    checkout refunds whatever of order.subtotal is still outstanding (the
    full amount for a direct whole-order cancel; 0 if _cancel_order_item
    already walked it down to nothing — though that path is COD-only today,
    see _cancel_order_item's docstring). Commits."""
    order.status = "cancelled"
    order.cancel_reason = reason
    order.cancel_note = (note or "").strip() or None
    order.cancelled_at = now
    order.cancelled_by_user_id = current_user.id

    # Delivery fee is distance-based (buyer <-> collection point), not tied to
    # vendor count, since every order is consolidated into one trip regardless
    # of how many vendors are represented — so cancelling one order out of a
    # multi-vendor cart never changes the fee. Only refund it in full when
    # every order in the checkout has been cancelled (nothing left to deliver).
    remaining_vendor_count = len({
        o.vendor_id for o in checkout.orders
        if o.id != order.id and o.status not in ("cancelled", "failed")
    })
    delivery_fee_refund = 0.0
    if remaining_vendor_count == 0:
        delivery_fee_refund = checkout.delivery_fee
        checkout.delivery_fee = 0.0
        checkout.status = "cancelled"
    checkout.total_amount = max(checkout.total_amount - order.subtotal - delivery_fee_refund, 0)

    refund_amount = order.subtotal + delivery_fee_refund

    # A cash-on-delivery order was never charged up front — there's no real
    # money to refund via the payment provider, so skip the payout attempt
    # (and the Refund row itself, which exists to track a monetary refund)
    # entirely. The restock/delivery-fee recompute above already covers
    # everything a COD cancellation needs.
    if checkout.payment_method == "mobile_money":
        refund = models.Refund(
            order_id=order.id,
            checkout_id=checkout.id,
            subtotal_refunded=order.subtotal,
            delivery_fee_refunded=delivery_fee_refund,
            amount=refund_amount,
            currency=checkout.currency,
            destination_phone=checkout.delivery_phone,
            destination_name=checkout.delivery_name,
            status="pending",
        )
        db.add(refund)
        db.flush()

        # The order cancellation itself (status, restock/delete, delivery-fee
        # recompute) is already final at this point regardless of what happens
        # below — a payout failure (network, provider, bad credentials) must
        # never look like the cancellation itself failed. So every outcome here
        # folds into refund.status="failed" + a normal 200 response, not an
        # HTTPException; the admin sees a cancelled order with a refund that
        # can be retried via /admin/refunds/{id}/retry, not a confusing
        # "retry" state on this endpoint that then 409s on a re-attempt
        # against an order that's already cancelled.
        _attempt_refund_payout(db, refund)

    db.commit()
    db.refresh(order)


def _cancel_order(db: Session, order: models.Order, body: schemas.AdminOrderStatusUpdate, current_user: models.User) -> schemas.AdminOrderOut:
    """Admin-only cancellation of an entire order — every item on it at once.
    Restocks each item, refunds the buyer via provider payout for a mobile
    money order, and recomputes the checkout's delivery-fee tier (see
    _finalize_order_cancellation).

    reason="item_unavailable" is deliberately NOT accepted here (see
    ORDER_LEVEL_CANCEL_REASONS) — only one item being out of stock used to be
    handled by cancelling (and deleting) the whole order, including any other,
    perfectly-fulfillable items on it. Use _cancel_order_item instead to take
    down just the one bad item without touching the rest."""
    if body.reason not in ORDER_LEVEL_CANCEL_REASONS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"reason must be one of: {', '.join(sorted(ORDER_LEVEL_CANCEL_REASONS))}. "
                "To mark a single item unavailable without cancelling the rest of the order, "
                "use PATCH /admin/orders/{order_id}/items/{order_item_id}/cancel instead."
            ),
        )
    if body.reason == "other" and not (body.note or "").strip():
        raise HTTPException(status_code=422, detail="A note is required when reason is 'other'")

    checkout = db.query(models.Checkout).filter(models.Checkout.id == order.checkout_id).with_for_update().first()
    now = datetime.utcnow()

    restocked = False
    # Same restock pattern as _release_checkout — sorted by item id to match
    # its deadlock-avoidance lock ordering.
    for oi in sorted(order.items, key=lambda oi: oi.item_id or 0):
        if not oi.item_id:
            continue
        item = db.query(models.Item).filter(models.Item.id == oi.item_id).with_for_update().first()
        if not item:
            continue
        was_sold_out = item.quantity == 0
        _adjust_item_stock(db, item, +oi.quantity, now)
        if was_sold_out and item.quantity > 0:
            restocked = True

    _finalize_order_cancellation(db, order, checkout, body.reason, body.note, current_user, now)

    if restocked:
        cache.feed_invalidate_all()
        cache.search_invalidate_all()
    cache.admin_stats_invalidate()

    return _serialize_admin_order(order)


def _cancel_order_item(db: Session, order: models.Order, order_item: models.OrderItem, body: schemas.AdminOrderItemCancelRequest, current_user: models.User) -> schemas.AdminOrderOut:
    """Admin-only cancellation of a single line item within an order (e.g.
    this one item turns out to be unavailable) — restocks (or, for
    reason="item_unavailable", deletes) just this item and shrinks
    order.subtotal/commission_amount/vendor_payout_amount and
    checkout.total_amount by exactly this item's share, leaving the order's
    other items and status untouched. If this was the order's last remaining
    item, the order collapses to "cancelled" the same way whole-order
    cancellation does (_finalize_order_cancellation).

    Mobile money refunds are tracked one-per-order (Refund.order_id is
    unique) — there's no row to record a partial, per-item refund against. So
    this only works for cash-on-delivery, where nothing was charged up front
    and there's nothing to refund either way. A mobile-money order with one
    bad item still has to be cancelled as a whole via _cancel_order."""
    checkout = db.query(models.Checkout).filter(models.Checkout.id == order.checkout_id).with_for_update().first()
    if checkout.payment_method == "mobile_money":
        raise HTTPException(
            status_code=409,
            detail=(
                "Mobile money orders can't have a single item cancelled — refunds are tracked "
                "per order, not per item. Cancel the whole order instead if a refund is owed."
            ),
        )
    if order.status not in ("paid", "picked_up"):
        raise HTTPException(status_code=409, detail=f"Cannot cancel an item on an order in status '{order.status}'")
    if order_item.item_id is None:
        raise HTTPException(status_code=409, detail="This item has already been cancelled")
    if body.reason not in CANCEL_REASONS:
        raise HTTPException(status_code=422, detail=f"reason must be one of: {', '.join(sorted(CANCEL_REASONS))}")
    if body.reason == "other" and not (body.note or "").strip():
        raise HTTPException(status_code=422, detail="A note is required when reason is 'other'")

    now = datetime.utcnow()
    item = db.query(models.Item).filter(models.Item.id == order_item.item_id).with_for_update().first()
    item_subtotal = order_item.price_at_purchase * order_item.quantity

    deleted_item_ids = []
    restocked = False
    if item:
        if body.reason == "item_unavailable":
            order_item.item_id = None
            db.flush()
            deleted_item_ids.append(item.id)
            _delete_item_assets_and_row(db, item)
        else:
            was_sold_out = item.quantity == 0
            _adjust_item_stock(db, item, +order_item.quantity, now)
            if was_sold_out and item.quantity > 0:
                restocked = True
            order_item.item_id = None
    else:
        order_item.item_id = None

    order_item.cancel_reason = body.reason
    order_item.cancel_note = (body.note or "").strip() or None
    order_item.cancelled_at = now
    order_item.cancelled_by_user_id = current_user.id

    # Shrink this order's running totals by exactly this item's share, scaled
    # off the order's existing commission split so a premium-vendor order
    # isn't re-split at today's (possibly different) commission rate.
    ratio = (order.commission_amount / order.subtotal) if order.subtotal else 0.0
    commission_delta = round(item_subtotal * ratio, 2)
    order.subtotal = max(order.subtotal - item_subtotal, 0)
    order.commission_amount = max(order.commission_amount - commission_delta, 0)
    order.vendor_payout_amount = max(order.vendor_payout_amount - (item_subtotal - commission_delta), 0)
    checkout.total_amount = max(checkout.total_amount - item_subtotal, 0)

    remaining_items = [oi for oi in order.items if oi.id != order_item.id and oi.item_id is not None]
    if remaining_items:
        db.commit()
        db.refresh(order)
    else:
        _finalize_order_cancellation(db, order, checkout, body.reason, body.note, current_user, now)

    if restocked or deleted_item_ids:
        cache.feed_invalidate_all()
        cache.search_invalidate_all()
    for iid in deleted_item_ids:
        cache.item_invalidate(iid)
    cache.admin_stats_invalidate()

    return _serialize_admin_order(order)

_ADMIN_ORDER_SECTION_STATUSES = {
    "pending": ["paid", "picked_up"],
    "complete": ["delivered"],
    "cancelled": ["cancelled"],
}

@app.get("/admin/orders", response_model=List[schemas.AdminOrderOut])
def list_admin_orders(
    section: str = "pending",
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    # Split by section (rather than always returning paid/picked_up/delivered
    # together) so the admin dashboard isn't forced to pull every delivered
    # order — which only grows over time — just to show what's pending.
    statuses = _ADMIN_ORDER_SECTION_STATUSES.get(section)
    if statuses is None:
        raise HTTPException(status_code=400, detail=f"Unknown section '{section}'")
    query = (
        db.query(models.Order)
        .options(
            joinedload(models.Order.checkout),
            joinedload(models.Order.vendor),
            joinedload(models.Order.refund),
            joinedload(models.Order.items).joinedload(models.OrderItem.item).selectinload(models.Item.images),
        )
        .filter(models.Order.status.in_(statuses))
    )
    if section == "cancelled":
        # status="cancelled" is also set by _release_checkout for a buyer
        # simply abandoning checkout without paying (explicit leave, or the
        # reservation-expiry sweep) — those never charged anything, so
        # there's no refund and nothing for an admin to act on. Only
        # _cancel_order (an actual admin decision on a paid order) sets
        # cancelled_by_user_id, so that's the signal that separates "an
        # admin cancelled this" from "a cart was abandoned" — the two share
        # a status value but nothing else about the review workflow.
        query = query.filter(models.Order.cancelled_by_user_id.isnot(None))
    orders = query.order_by(models.Order.created_at.desc()).limit(500).all()
    return [_serialize_admin_order(order) for order in orders]

@app.patch("/admin/orders/{order_id}/status", response_model=schemas.AdminOrderOut)
def update_admin_order_status(
    order_id: int,
    body: schemas.AdminOrderStatusUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    # Locked so two concurrent PATCHes for the same order (a double-click, or
    # a retried request) can't both pass the transition check before either
    # commits — without this, the second one would fail at commit time with
    # an unhandled IntegrityError from the wallet transaction's order_id
    # unique constraint instead of a clean, expected response.
    order = db.query(models.Order).filter(models.Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    allowed_next = _ADMIN_ORDER_STATUS_TRANSITIONS.get(order.status, set())
    if body.status not in allowed_next:
        raise HTTPException(status_code=409, detail=f"Cannot move order from '{order.status}' to '{body.status}'")

    if body.status == "cancelled":
        return _cancel_order(db, order, body, current_user)

    order.status = body.status
    if body.status == "picked_up":
        # The buyer gets one "on delivery" text for the whole checkout, not
        # one per vendor — so only send it once this was the last of the
        # checkout's still-active orders to reach picked_up. (Excludes the
        # current order from the query rather than relying on autoflush,
        # since the session has autoflush=False.)
        still_pending = db.query(models.Order).filter(
            models.Order.checkout_id == order.checkout_id,
            models.Order.id != order.id,
            models.Order.status.notin_(["picked_up", "delivered", "cancelled"]),
        ).count()
        if still_pending == 0:
            sms.send_sms(order.checkout.delivery_phone if order.checkout else None, sms.order_picked_up_message(order))
    db.commit()
    db.refresh(order)
    return _serialize_admin_order(order)

@app.patch("/admin/orders/{order_id}/items/{order_item_id}/cancel", response_model=schemas.AdminOrderOut)
def cancel_admin_order_item(
    order_id: int,
    order_item_id: int,
    body: schemas.AdminOrderItemCancelRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    # Locked for the same double-click/retry reason as update_admin_order_status.
    order = db.query(models.Order).filter(models.Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    order_item = db.query(models.OrderItem).filter(
        models.OrderItem.id == order_item_id, models.OrderItem.order_id == order_id,
    ).with_for_update().first()
    if not order_item:
        raise HTTPException(status_code=404, detail="Order item not found")

    return _cancel_order_item(db, order, order_item, body, current_user)

@app.patch("/admin/checkouts/{checkout_id}/deliver", response_model=List[schemas.AdminOrderOut])
def deliver_checkout(
    checkout_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(require_admin),
):
    # Locked for the same reason as update_admin_order_status: two concurrent
    # requests for the same checkout must not both pass the "all picked up"
    # check before either commits.
    orders = (
        db.query(models.Order)
        .filter(models.Order.checkout_id == checkout_id)
        .with_for_update()
        .all()
    )
    if not orders:
        raise HTTPException(status_code=404, detail="Checkout not found")

    active_orders = [o for o in orders if o.status != "cancelled"]
    if not active_orders:
        raise HTTPException(status_code=409, detail="Every order in this checkout was cancelled")
    not_picked_up = [o for o in active_orders if o.status != "picked_up"]
    if not_picked_up:
        raise HTTPException(
            status_code=409,
            detail="Every vendor's order must be picked up before the checkout can be marked delivered",
        )

    for order in active_orders:
        order.status = "delivered"
        # Credits the vendor's wallet with their share. The order_id unique
        # constraint on VendorWalletTransaction is a second line of defense
        # against double-crediting on top of the state machine above already
        # preventing a re-transition into "delivered".
        old_balance = _vendor_wallet_balance(db, order.vendor_id)
        db.add(models.VendorWalletTransaction(
            vendor_id=order.vendor_id,
            amount=order.vendor_payout_amount,
            reason="delivery",
            order_id=order.id,
        ))
        new_balance = old_balance + order.vendor_payout_amount
        sms.send_sms(order.vendor.whatsapp if order.vendor else None, sms.order_delivered_vendor_message(order, new_balance))

    db.commit()
    for order in active_orders:
        db.refresh(order)
    return [_serialize_admin_order(order) for order in active_orders]

# ---------------------------------------------------------------------------
# Vendor wallet & withdrawals
# ---------------------------------------------------------------------------

# Mirrors Nylon Pay's own MIN_DISBURSEMENT_AMOUNT — a payout below this fails
# at the provider regardless of what we send.
MIN_PAYOUT_AMOUNT_UGX = 5000

# A failed withdrawal stops being retryable once it's this old — past this
# window it's more likely the vendor's details have gone stale (changed
# phone, etc.) or they've already been paid out some other way, so an admin
# retrying it blind is more likely to cause confusion than help. Measured
# from the most recent failed attempt (reviewed_at), not the original
# request, so retrying resets the clock rather than racing the original one.
WITHDRAWAL_RETRY_WINDOW = timedelta(days=2)

def _vendor_wallet_balance(db: Session, vendor_id: int) -> float:
    return db.query(func.coalesce(func.sum(models.VendorWalletTransaction.amount), 0.0)).filter(
        models.VendorWalletTransaction.vendor_id == vendor_id
    ).scalar()

def _withdrawal_is_retryable(w: models.VendorWithdrawal) -> bool:
    return (
        w.status == "failed"
        and w.reviewed_at is not None
        and datetime.utcnow() - w.reviewed_at <= WITHDRAWAL_RETRY_WINDOW
    )

def _serialize_admin_withdrawal(w: models.VendorWithdrawal, vendor: Optional[models.Vendor] = None) -> schemas.AdminWithdrawalOut:
    vendor = vendor or w.vendor
    return schemas.AdminWithdrawalOut(
        id=w.id, vendor_id=w.vendor_id,
        vendor_name=vendor.name if vendor else None,
        destination_phone=w.destination_phone,
        amount=w.amount, status=w.status,
        failure_reason=w.failure_reason,
        requested_at=w.requested_at, reviewed_at=w.reviewed_at,
        retryable=_withdrawal_is_retryable(w),
    )

def _serialize_withdrawal(w: models.VendorWithdrawal) -> schemas.VendorWithdrawalOut:
    return schemas.VendorWithdrawalOut(
        id=w.id, amount=w.amount, status=w.status,
        requested_at=w.requested_at, reviewed_at=w.reviewed_at,
        failure_reason=w.failure_reason,
    )

@app.get("/vendor/me/wallet", response_model=schemas.VendorWalletStatus)
def get_vendor_wallet(db: Session = Depends(get_db), current_user: models.User = Depends(require_vendor)):
    balance = _vendor_wallet_balance(db, current_user.vendor_id)
    pending = (
        db.query(models.VendorWithdrawal)
        .filter(models.VendorWithdrawal.vendor_id == current_user.vendor_id, models.VendorWithdrawal.status == "pending_approval")
        .order_by(models.VendorWithdrawal.id.desc())
        .first()
    )
    # "processing" (ambiguous/on_hold at the provider, being reconciled) and a
    # still-admin-retryable "failed" both mean the same thing to the vendor:
    # this isn't resolved yet, don't let them start a new one. "processing"
    # has no window (only reconciliation moves it forward); "failed" only
    # counts while WITHDRAWAL_RETRY_WINDOW hasn't lapsed.
    in_progress = None
    if not pending:
        candidate = (
            db.query(models.VendorWithdrawal)
            .filter(models.VendorWithdrawal.vendor_id == current_user.vendor_id, models.VendorWithdrawal.status.in_(("processing", "failed")))
            .order_by(models.VendorWithdrawal.id.desc())
            .first()
        )
        if candidate and (candidate.status == "processing" or _withdrawal_is_retryable(candidate)):
            in_progress = candidate
    return schemas.VendorWalletStatus(
        balance=balance,
        currency="UGX",
        min_payout_amount=MIN_PAYOUT_AMOUNT_UGX,
        pending_withdrawal=_serialize_withdrawal(pending) if pending else None,
        in_progress_withdrawal=_serialize_withdrawal(in_progress) if in_progress else None,
    )

@app.post("/vendor/me/wallet/withdraw", response_model=schemas.VendorWalletStatus)
def request_vendor_withdrawal(db: Session = Depends(get_db), current_user: models.User = Depends(require_vendor)):
    # Locked so two rapid clicks (or a retry) can't both pass the
    # no-pending-withdrawal check before either commits.
    vendor = db.query(models.Vendor).filter(models.Vendor.id == current_user.vendor_id).with_for_update().first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    unresolved = (
        db.query(models.VendorWithdrawal)
        .filter(models.VendorWithdrawal.vendor_id == vendor.id, models.VendorWithdrawal.status.in_(("pending_approval", "processing", "failed")))
        .all()
    )
    if any(w.status == "pending_approval" for w in unresolved):
        raise HTTPException(status_code=409, detail="You already have a withdrawal awaiting approval.")
    # "processing" means the payout is genuinely still alive/ambiguous at the
    # provider (see _attempt_withdrawal_payout) — there's no window here,
    # since we don't know its outcome yet; only reconciliation can move it
    # out of this state. Letting the vendor request again in the meantime is
    # exactly how the same money ends up paid out twice.
    if any(w.status == "processing" for w in unresolved):
        raise HTTPException(
            status_code=409,
            detail="Your last withdrawal is still being processed — we'll have it completed shortly. If it doesn't go through within a couple of hours, please contact us.",
        )
    # A failed attempt is an admin's to retry (see WITHDRAWAL_RETRY_WINDOW), not
    # the vendor's — letting them submit a fresh request in the meantime is
    # exactly how the same money ends up requested twice while the original
    # attempt is still being sorted out. Once it's past the window, nothing
    # else can act on it, so a new request is fine again.
    if any(_withdrawal_is_retryable(w) for w in unresolved):
        raise HTTPException(
            status_code=409,
            detail="Your last withdrawal is still being processed — we'll have it completed shortly. If it doesn't go through within a couple of hours, please contact us.",
        )

    balance = _vendor_wallet_balance(db, vendor.id)
    if balance <= 0:
        raise HTTPException(status_code=400, detail="Your wallet balance is empty.")
    # Nylon Pay rejects payouts below this at the provider level (MIN_DISBURSEMENT_AMOUNT).
    # Blocking it here avoids an admin approving a withdrawal that's doomed to fail
    # and get auto-reversed by approve_withdrawal()'s error path.
    if balance < MIN_PAYOUT_AMOUNT_UGX:
        raise HTTPException(
            status_code=400,
            detail=f"Your balance (UGX {balance:,.0f}) is below the UGX {MIN_PAYOUT_AMOUNT_UGX:,} minimum withdrawal amount.",
        )

    withdrawal = models.VendorWithdrawal(
        vendor_id=vendor.id,
        amount=balance,
        destination_phone=vendor.whatsapp,
        status="pending_approval",
    )
    db.add(withdrawal)
    db.flush()
    # Debited immediately — the vendor's balance drops to 0 the moment they
    # request a withdrawal, not once an admin later approves it. If the
    # request is rejected or the payout fails, a reversing credit restores it.
    db.add(models.VendorWalletTransaction(
        vendor_id=vendor.id,
        amount=-balance,
        reason="withdrawal_requested",
        withdrawal_id=withdrawal.id,
    ))
    db.commit()

    for phone in sms.admin_alert_phones():
        sms.send_sms(phone, sms.withdrawal_requested_admin_message(withdrawal, vendor.name))

    return schemas.VendorWalletStatus(
        balance=0.0,
        currency="UGX",
        min_payout_amount=MIN_PAYOUT_AMOUNT_UGX,
        pending_withdrawal=_serialize_withdrawal(withdrawal),
    )

@app.get("/admin/payment-provider-status", response_model=schemas.PaymentProviderHealth)
@limiter.limit("10/minute")
def check_payment_provider_status(request: Request, current_user: models.User = Depends(require_admin)):
    """Lets an admin check whether Nylon Pay's API is reachable before
    retrying a withdrawal, instead of probing it with a real payout attempt.
    Only confirms the API itself is up — Nylon Pay can pause a specific
    action (e.g. payouts) while the rest keeps working; see
    NylonPayProvider.health_check()'s docstring for why that can't be
    distinguished without sending a real payout."""
    provider = payments.get_provider(settings.DEFAULT_PAYMENT_PROVIDER)
    result = provider.health_check()
    return schemas.PaymentProviderHealth(healthy=result.healthy, message=result.message)

@app.get("/admin/withdrawals", response_model=List[schemas.AdminWithdrawalOut])
def list_admin_withdrawals(db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    withdrawals = (
        db.query(models.VendorWithdrawal)
        .options(joinedload(models.VendorWithdrawal.vendor))
        .order_by(models.VendorWithdrawal.requested_at.desc())
        .all()
    )
    return [_serialize_admin_withdrawal(w) for w in withdrawals]

def _reverse_withdrawal(db: Session, withdrawal: models.VendorWithdrawal, reason: str) -> None:
    """Restores the vendor's balance for a withdrawal that didn't go
    through. `reason` is "rejected" (an admin explicitly declined it — final,
    nothing left to retry) or "failed" (a payout attempt itself failed — an
    admin can retry it within WITHDRAWAL_RETRY_WINDOW, so the vendor is told
    to sit tight rather than to take any action, since a new request of
    their own would just create a second live attempt on top of this one).

    A "failed" reason can fire repeatedly across retries of the same
    withdrawal (each retry that doesn't pan out reverses it again) — the SMS
    for that is sent only once per withdrawal, on the first failure, so a
    string of retries doesn't spam the vendor with the same "still working
    on it" text. Detected by checking for an earlier reversal row rather than
    a dedicated column, since this function itself is the only thing that
    ever creates one."""
    already_failed_before = reason == "failed" and db.query(models.VendorWalletTransaction).filter(
        models.VendorWalletTransaction.withdrawal_id == withdrawal.id,
        models.VendorWalletTransaction.reason == "withdrawal_reversed",
    ).first() is not None
    db.add(models.VendorWalletTransaction(
        vendor_id=withdrawal.vendor_id,
        amount=withdrawal.amount,
        reason="withdrawal_reversed",
        withdrawal_id=withdrawal.id,
    ))
    if reason == "rejected":
        vendor_name = withdrawal.vendor.name if withdrawal.vendor else "there"
        sms.send_sms(withdrawal.destination_phone, sms.withdrawal_rejected_message(withdrawal, vendor_name))
    elif not already_failed_before:
        vendor_name = withdrawal.vendor.name if withdrawal.vendor else "there"
        sms.send_sms(withdrawal.destination_phone, sms.withdrawal_failed_message(withdrawal, vendor_name))

def _attempt_withdrawal_payout(db: Session, withdrawal: models.VendorWithdrawal, vendor: Optional[models.Vendor], current_user: models.User) -> None:
    """Calls the payment provider to actually send the payout and updates
    withdrawal.status/failure_reason/provider_ref accordingly. Shared by the
    initial approval and a later retry of a failed one — same call, same
    bookkeeping either way. Three possible outcomes: "paid" (confirmed
    success), "processing" (ambiguous/on_hold — left untouched, no reversal,
    resolved later by reconciliation), or "failed" (confirmed dead — reversed).
    Raises HTTPException(502) only if the provider call couldn't even be
    attempted (e.g. get_provider() itself failing) — a genuine in-call
    failure/ambiguity from the provider is handled by the three-way branch
    above, not this exception path."""
    tx_ref = f"PAYOUT-{withdrawal.id}-{uuid.uuid4().hex[:10]}"
    provider_name = settings.DEFAULT_PAYMENT_PROVIDER
    try:
        provider = payments.get_provider(provider_name)
        result = provider.payout(
            tx_ref=tx_ref,
            amount=withdrawal.amount,
            currency="UGX",
            destination_phone=withdrawal.destination_phone,
            destination_name=vendor.name if vendor else "Thrifter vendor",
            description=f"Thrifter payout #{withdrawal.id}",
        )
    except Exception as e:
        logger.error(f"Payout attempt failed for withdrawal {withdrawal.id}: {str(e)}", exc_info=True)
        withdrawal.status = "failed"
        withdrawal.failure_reason = str(e)
        withdrawal.provider = provider_name
        withdrawal.reviewed_at = datetime.utcnow()
        withdrawal.reviewed_by_user_id = current_user.id
        _reverse_withdrawal(db, withdrawal, "failed")
        db.commit()
        raise HTTPException(status_code=502, detail="Could not reach payment provider, please try again")

    withdrawal.provider = provider_name
    withdrawal.provider_ref = result.provider_ref
    withdrawal.reviewed_at = datetime.utcnow()
    withdrawal.reviewed_by_user_id = current_user.id
    if result.success:
        withdrawal.status = "paid"
        sms.send_sms(withdrawal.destination_phone, sms.withdrawal_paid_message(withdrawal, vendor.name if vendor else "there"))
    elif result.status == "pending":
        # Ambiguous / on_hold / still in flight at the provider — the request
        # may genuinely still resolve to a real payout, so the debit must NOT
        # be reversed and this must NOT be offered for retry: doing either
        # is exactly how the same money ends up requested (and paid) twice.
        # _run_reconciliation_sweep checks provider_ref periodically and only
        # resolves this once Nylon Pay gives a real terminal answer.
        withdrawal.status = "processing"
        withdrawal.failure_reason = None
    else:
        withdrawal.status = "failed"
        withdrawal.failure_reason = result.failure_reason
        _reverse_withdrawal(db, withdrawal, "failed")
    db.commit()
    db.refresh(withdrawal)

@app.patch("/admin/withdrawals/{withdrawal_id}/approve", response_model=schemas.AdminWithdrawalOut)
def approve_withdrawal(withdrawal_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    # Locked so a double-click (or any near-simultaneous second call) can't
    # both read status="pending_approval" before either commits — without
    # this, both would independently fire a real payout and each reverse the
    # same single debit, inflating the vendor's wallet with money that was
    # never actually returned. This is exactly how a prior incident happened.
    withdrawal = db.query(models.VendorWithdrawal).filter(models.VendorWithdrawal.id == withdrawal_id).with_for_update().first()
    if not withdrawal:
        raise HTTPException(status_code=404, detail="Withdrawal not found")
    if withdrawal.status != "pending_approval":
        raise HTTPException(status_code=409, detail=f"Withdrawal is already '{withdrawal.status}'")

    vendor = db.query(models.Vendor).filter(models.Vendor.id == withdrawal.vendor_id).first()
    _attempt_withdrawal_payout(db, withdrawal, vendor, current_user)
    return _serialize_admin_withdrawal(withdrawal, vendor)

@app.patch("/admin/withdrawals/{withdrawal_id}/retry", response_model=schemas.AdminWithdrawalOut)
def retry_withdrawal(withdrawal_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    """Re-attempts a failed payout without the vendor having to submit a new
    withdrawal request. A failed attempt already reversed (credited back)
    its debit — see _reverse_withdrawal — so this re-debits the same amount
    for the new attempt first, exactly as the original request did, then
    runs the same payout logic approve_withdrawal uses."""
    withdrawal = db.query(models.VendorWithdrawal).filter(models.VendorWithdrawal.id == withdrawal_id).with_for_update().first()
    if not withdrawal:
        raise HTTPException(status_code=404, detail="Withdrawal not found")
    if withdrawal.status != "failed":
        raise HTTPException(status_code=409, detail=f"Only a failed withdrawal can be retried (this one is '{withdrawal.status}')")
    if not _withdrawal_is_retryable(withdrawal):
        raise HTTPException(
            status_code=409,
            detail=f"This withdrawal failed more than {WITHDRAWAL_RETRY_WINDOW.days} days ago and can no longer be retried — ask the vendor to submit a new withdrawal request.",
        )

    vendor = db.query(models.Vendor).filter(models.Vendor.id == withdrawal.vendor_id).with_for_update().first()
    balance = _vendor_wallet_balance(db, withdrawal.vendor_id)
    if balance < withdrawal.amount:
        raise HTTPException(
            status_code=409,
            detail=f"Vendor's current balance (UGX {balance:,.0f}) no longer covers this UGX {withdrawal.amount:,.0f} withdrawal.",
        )

    db.add(models.VendorWalletTransaction(
        vendor_id=withdrawal.vendor_id,
        amount=-withdrawal.amount,
        reason="withdrawal_requested",
        withdrawal_id=withdrawal.id,
    ))
    withdrawal.failure_reason = None
    db.flush()

    _attempt_withdrawal_payout(db, withdrawal, vendor, current_user)
    return _serialize_admin_withdrawal(withdrawal, vendor)

@app.patch("/admin/refunds/{refund_id}/retry", response_model=schemas.AdminRefundOut)
def retry_refund(refund_id: int, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Re-attempts a failed buyer refund. Only safe to use when the stored
    failure_reason indicates a clean rejection (e.g. a provider outage/
    maintenance message) rather than a genuinely ambiguous outcome that
    might have actually gone through — see _attempt_refund_payout. There's
    no automated distinction yet, so this is an admin judgment call, same
    as reading the failure_reason before clicking retry."""
    refund = db.query(models.Refund).filter(models.Refund.id == refund_id).with_for_update().first()
    if not refund:
        raise HTTPException(status_code=404, detail="Refund not found")
    if refund.status != "failed":
        raise HTTPException(status_code=409, detail=f"Refund is already '{refund.status}'")

    _attempt_refund_payout(db, refund)
    db.commit()
    db.refresh(refund)
    return refund

@app.patch("/admin/withdrawals/{withdrawal_id}/reject", response_model=schemas.AdminWithdrawalOut)
def reject_withdrawal(withdrawal_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    withdrawal = db.query(models.VendorWithdrawal).filter(models.VendorWithdrawal.id == withdrawal_id).first()
    if not withdrawal:
        raise HTTPException(status_code=404, detail="Withdrawal not found")
    if withdrawal.status != "pending_approval":
        raise HTTPException(status_code=409, detail=f"Withdrawal is already '{withdrawal.status}'")

    withdrawal.status = "rejected"
    withdrawal.reviewed_at = datetime.utcnow()
    withdrawal.reviewed_by_user_id = current_user.id
    _reverse_withdrawal(db, withdrawal, "rejected")
    db.commit()
    db.refresh(withdrawal)
    vendor = db.query(models.Vendor).filter(models.Vendor.id == withdrawal.vendor_id).first()
    return _serialize_admin_withdrawal(withdrawal, vendor)

@app.get("/vendors", response_model=List[schemas.VendorInfo])
def list_vendors(db: Session = Depends(get_db)):
    vendors = db.query(models.Vendor).filter(_vendor_visible_filter()).all()
    result = []
    for v in vendors:
        count = db.query(models.Item).filter(models.Item.vendor_id == v.id).count()
        result.append(schemas.VendorInfo(id=v.id, name=v.name, whatsapp=v.whatsapp, item_count=count))
    return result

@app.get("/vendors/search", response_model=List[schemas.VendorSearchResult])
@limiter.limit("30/minute")
def search_vendors(request: Request, q: str, db: Session = Depends(get_db)):
    # Registered ahead of /vendors/{name} — a literal "search" segment would
    # otherwise be swallowed by that route's {name} path param.
    q = q.strip()
    if len(q) < 2:
        return []
    rows = (
        db.query(models.Vendor, func.count(models.Item.id))
        .outerjoin(models.Item, and_(models.Item.vendor_id == models.Vendor.id, models.Item.is_hidden == False))
        .filter(_vendor_visible_filter(), models.Vendor.name.ilike(f"%{q}%"))
        .group_by(models.Vendor.id)
        .order_by(models.Vendor.is_pinned.desc(), models.Vendor.name.asc())
        .limit(5)
        .all()
    )
    return [
        schemas.VendorSearchResult(
            id=v.id, name=v.name, banner_image=v.banner_image,
            banner_fallback_url=cloudinary_fallback_url(v.banner_cloudinary_id),
            location=v.location, item_count=count,
        )
        for v, count in rows
    ]

@app.get("/vendors/{name}", response_model=schemas.VendorProfile)
def get_vendor(name: str, db: Session = Depends(get_db), current_user: Optional[models.User] = Depends(get_optional_user)):
    vendor = db.query(models.Vendor).filter(models.Vendor.name.ilike(name)).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")
    vendor_premium.sync_vendor_item_visibility(db, vendor)
    is_owner = bool(current_user and current_user.vendor_id == vendor.id)
    item_count_query = db.query(func.count(models.Item.id)).filter(
        models.Item.vendor_id == vendor.id, models.Item.quantity > 0
    )
    if not is_owner:
        item_count_query = item_count_query.filter(models.Item.is_hidden == False)
    # A non-owner viewing a vendor that isn't marketplace-visible sees the
    # profile itself, just with nothing listed — not a 404.
    item_count = 0 if (not is_owner and not _vendor_is_visible(vendor)) else item_count_query.scalar()
    hidden_item_count = None
    if is_owner:
        hidden_item_count = db.query(func.count(models.Item.id)).filter(
            models.Item.vendor_id == vendor.id, models.Item.is_hidden == True
        ).scalar()
    return schemas.VendorProfile(
        id=vendor.id,
        name=vendor.name,
        item_count=item_count,
        banner_image=vendor.banner_image,
        banner_fallback_url=cloudinary_fallback_url(vendor.banner_cloudinary_id)
            if storage.is_r2_url(vendor.banner_image) else None,
        description=vendor.description,
        # Pickup location is internal logistics data — only the vendor
        # themselves sees it (used to pre-fill their own settings form),
        # never shown on the public store page.
        location=vendor.location if is_owner else None,
        is_premium=vendor_premium.is_vendor_premium(db, vendor.id),
        hidden_item_count=hidden_item_count,
        marketplace_visible=_vendor_is_visible(vendor) if is_owner else None,
        phone_verified=(vendor.phone_verified_at is not None) if is_owner else None,
    )

@app.put("/vendor/me", response_model=schemas.UserInfo)
def update_vendor_profile(
    body: schemas.VendorUpdate,
    current=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current or not current.is_vendor:
        raise HTTPException(status_code=403, detail="Vendor account required")
    vendor = db.query(models.Vendor).filter(models.Vendor.id == current.vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    new_name = body.name.strip()
    if new_name.lower() != vendor.name.lower():
        taken = db.query(models.Vendor).filter(
            models.Vendor.name.ilike(new_name),
            models.Vendor.id != vendor.id
        ).first()
        if taken:
            raise HTTPException(status_code=400, detail="Store name already taken")

    formatted_whatsapp = format_whatsapp_number(body.whatsapp)
    if not formatted_whatsapp:
        raise HTTPException(status_code=400, detail="Invalid WhatsApp number")

    vendor.name = new_name
    vendor.whatsapp = formatted_whatsapp
    vendor.description = body.description
    vendor.location = body.location
    db.commit()
    db.refresh(vendor)

    cache.user_invalidate(current.id)
    cache.feed_invalidate_all()
    cache.search_invalidate_all()

    return schemas.UserInfo(
        id=current.id, email=current.email,
        is_vendor=current.is_vendor, is_admin=current.is_admin,
        vendor_name=vendor.name, vendor_whatsapp=vendor.whatsapp,
        is_premium=vendor_premium.is_vendor_premium(db, vendor.id),
    )

def _issue_vendor_verify_sms(db: Session, vendor: "models.Vendor") -> str:
    """Shared by the self-serve settings-panel button and the automatic send
    on signup/upgrade. Returns 'sent', 'already_verified', or 'no_phone'."""
    if not vendor.whatsapp:
        return "no_phone"
    if vendor.phone_verified_at:
        return "already_verified"

    token = vendor_verify.make_vendor_verify_token(vendor.id, channel="sms")
    code = secrets.token_urlsafe(6)
    while db.query(models.ShortLink).filter(models.ShortLink.code == code).first():
        code = secrets.token_urlsafe(6)
    db.add(models.ShortLink(code=code, vendor_id=vendor.id, token=token))
    db.commit()

    short_link = f"{settings.BACKEND_BASE_URL}/s/{code}"
    sms.send_sms(vendor.whatsapp, sms.phone_verification_message(vendor.name, short_link))
    return "sent"

@app.post("/vendor/me/verify-sms")
@limiter.limit("3/minute")
def send_vendor_phone_verification(request: Request, current_user: models.User = Depends(require_vendor), db: Session = Depends(get_db)):
    """Self-serve alternative to the admin's bulk SMS campaign — a vendor can
    request their own verification link on demand from their settings panel."""
    vendor = db.query(models.Vendor).filter(models.Vendor.id == current_user.vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")
    status = _issue_vendor_verify_sms(db, vendor)
    if status == "no_phone":
        raise HTTPException(status_code=400, detail="Add a WhatsApp number before requesting verification.")
    return {"status": status}

@app.post("/vendor/me/banner")
async def upload_vendor_banner(
    file: UploadFile = File(...),
    current=Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not current or not current.is_vendor:
        raise HTTPException(status_code=403, detail="Vendor account required")
    vendor = db.query(models.Vendor).filter(models.Vendor.id == current.vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    content = await file.read()
    loop = asyncio.get_event_loop()
    new_banner_url = await loop.run_in_executor(None, storage.upload_image, content, "banners")

    # New banner is safely stored — now remove the old one from both stores
    # (a dual-written banner has an asset in each)
    if vendor.banner_cloudinary_id:
        try:
            cloudinary.uploader.destroy(vendor.banner_cloudinary_id)
        except Exception:
            pass
    if storage.is_r2_url(vendor.banner_image):
        storage.delete_image(vendor.banner_image)

    vendor.banner_image = new_banner_url
    vendor.banner_cloudinary_id = await loop.run_in_executor(
        None, cloudinary_backup, content, "thrifter_vendor_banners", f"banner for vendor {vendor.id}"
    )
    db.commit()

    return {
        "banner_image": vendor.banner_image,
        "banner_fallback_url": cloudinary_fallback_url(vendor.banner_cloudinary_id),
    }

@app.get("/search", response_model=List[schemas.Item])
@limiter.limit("30/minute")
def search_items(request: Request, query: str, db: Session = Depends(get_db), current_user = Depends(get_current_user)):
    logger.info(f"AI Search query: {query}")
    try:
        # Cache key includes the user so a logged-in buyer's vendor-block list
        # (below) never leaks a filtered result set into another user's or
        # anonymous cache hit — mirrors the feed's user_segment pattern.
        cache_key = f"u{current_user.id}:{query}" if current_user else query
        cached = cache.search_get(cache_key)
        if cached is not None:
            return cached

        blocked_vendor_ids = set()
        if current_user:
            blocked_vendor_ids = {
                row[0] for row in db.query(models.VendorBlock.vendor_id).filter(models.VendorBlock.user_id == current_user.id)
            }

        # 1. Get AI embedding for the text query
        query_emb = search_engine.get_text_embedding(query)

        # 2. Vector search using pgvector HNSW index (cosine distance).
        # No JOIN here — the join prevents the planner from using the HNSW index.
        # Vendor active-status filtering is done in Python after selectinload.
        raw_vector = (
            db.query(models.Item)
            .options(defer(models.Item.embedding), selectinload(models.Item.vendor))
            .filter(models.Item.embedding.isnot(None))
            .order_by(models.Item.embedding.cosine_distance(query_emb.tolist()))
            .limit(60)
            .all()
        )
        vector_results = [
            it for it in raw_vector
            if it.quantity > 0 and (it.vendor_id is None or _vendor_is_visible(it.vendor)) and not it.is_hidden
            and it.vendor_id not in blocked_vendor_ids
        ][:40]

        # 3. Keyword search (exact matches)
        keyword_results = (
            db.query(models.Item)
            .options(defer(models.Item.embedding))
            .outerjoin(models.Vendor, models.Item.vendor_id == models.Vendor.id)
            .filter(
                or_(models.Item.vendor_id == None, _vendor_visible_filter()),
                models.Item.quantity > 0,
                models.Item.is_hidden == False,
                ~models.Item.vendor_id.in_(blocked_vendor_ids) if blocked_vendor_ids else True,
                or_(
                    models.Item.name.ilike(f"%{query}%"),
                    models.Item.description.ilike(f"%{query}%")
                )
            )
            .limit(20)
            .all()
        )

        # Combine results, prioritizing vector search but ensuring keywords are included
        seen_ids = set()
        combined = []

        for it in vector_results + keyword_results:
            if it.id not in seen_ids:
                combined.append(serialize_item(it))
                seen_ids.add(it.id)

        result = combined[:30]
        cache.search_set(cache_key, result)
        logger.info(f"AI Search returned {len(result)} combined results")
        return result
    except Exception as e:
        logger.error(f"AI Search failed: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Search failed")

@app.post("/outfit-search")
async def outfit_search(file: UploadFile = File(...), db: Session = Depends(get_db)):
    logger.info(f"Image search request: {file.filename}")
    try:
        content = await file.read()

        def _embed():
            from PIL import Image as PILImage
            img = PILImage.open(io.BytesIO(content)).convert("RGB")
            img.thumbnail((512, 512), PILImage.LANCZOS)
            return search_engine.get_image_embedding_from_file(img)

        loop = asyncio.get_event_loop()
        input_emb = await loop.run_in_executor(None, _embed)

        items = (
            db.query(models.Item)
            .options(defer(models.Item.embedding), selectinload(models.Item.images), selectinload(models.Item.vendor))
            .filter(models.Item.embedding.isnot(None))
            .order_by(models.Item.embedding.cosine_distance(input_emb.tolist()))
            .limit(50)
            .all()
        )
        # Filtered in Python (not a JOIN) for the same reason as search_items'
        # vector branch: preserves the HNSW index query plan.
        items = [
            it for it in items
            if not it.is_hidden and it.quantity > 0 and (it.vendor_id is None or _vendor_is_visible(it.vendor))
        ]

        if not items:
            return []

        return [serialize_item(it) for it in items]
    except Exception as e:
        logger.error(f"Image search failed: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Image search failed")

@app.post("/outfit-builder")
async def outfit_builder(file: UploadFile = File(...), db: Session = Depends(get_db)):
    """
    Analyzes an inspiration image and suggests outfit combinations 
    from the current database items.
    """
    try:
        content = await file.read()
        input_emb = search_engine.get_image_embedding_from_file(io.BytesIO(content))
    except Exception as e:
        logger.error(f"Image processing failed: {e}")
        raise HTTPException(status_code=500, detail=f"Image processing failed: {e}")
    
    # Use pgvector to get top 50 candidates
    items = (
        db.query(models.Item)
        .outerjoin(models.Vendor, models.Item.vendor_id == models.Vendor.id)
        .filter(or_(models.Item.vendor_id == None, _vendor_visible_filter()))
        .filter(models.Item.quantity > 0)
        .filter(models.Item.is_hidden == False)
        .order_by(models.Item.embedding.l2_distance(input_emb.tolist()))
        .limit(50)
        .all()
    )
    
    if not items:
        return {"outfits": []}
    
    groups = {"tops": [], "bottoms": [], "dresses": [], "accessories": []}
    
    for it in items:
        # Distance to score (rough conversion)
        dist = db.query(models.Item.embedding.l2_distance(input_emb.tolist())).filter(models.Item.id == it.id).scalar()
        score = max(0.1, 1.0 - (dist / 1.5))
        
        # Use structured item_type instead of keywords
        if it.item_type == "dress":
            groups["dresses"].append((score, it))
        elif it.item_type == "bottom":
            groups["bottoms"].append((score, it))
        elif it.item_type == "top":
            groups["tops"].append((score, it))
        elif it.item_type == "accessory":
            groups["accessories"].append((score, it))
        else:
            # Fallback for old items or unspecified types
            groups["tops"].append((score * 0.8, it))

    # Sort groups
    for k in groups:
        groups[k] = sorted(groups[k], key=lambda x: x[0], reverse=True)

    outfits = []
    
    # Create up to 3 combinations
    for i in range(min(3, len(groups["tops"]), len(groups["bottoms"]))):
        # Pick top and bottom that might go together
        _, t_it = groups["tops"][i]
        _, b_it = groups["bottoms"][i]
        
        outfits.append({
            "type": "combination",
            "top": serialize_item(t_it),
            "bottom": serialize_item(b_it),
            "score": (groups["tops"][i][0] + groups["bottoms"][i][0]) / 2
        })

    # 2. Add standalone Dresses as outfits
    for i in range(min(3, len(groups["dresses"]))):
        score, it = groups["dresses"][i]
        outfits.append({
            "type": "standalone",
            "item": serialize_item(it),
            "score": score
        })

    # If no outfits found, just return the top matches as standalone
    if not outfits and items:
        for i in range(min(3, len(items))):
            it = items[i]
            # Score calculation
            dist = db.query(models.Item.embedding.l2_distance(input_emb.tolist())).filter(models.Item.id == it.id).scalar()
            score = max(0.1, 1.0 - (dist / 1.5))
            outfits.append({
                "type": "standalone",
                "item": serialize_item(it),
                "score": score
            })
    
    # Sort final outfits by score and limit to top 3
    outfits = sorted(outfits, key=lambda x: x["score"], reverse=True)[:3]
    
    return {"outfits": outfits}

@app.delete("/items/{item_id}", status_code=204)
def delete_item(
    item_id: int,
    db: Session = Depends(get_db),
    current: models.User = Depends(get_current_user),
):
    if not current or not current.is_vendor:
        raise HTTPException(status_code=403, detail="Vendor account required")
    # Locked so a concurrent checkout can't be mid-reservation against this
    # item while we detach its order history and delete it out from under it.
    item = db.query(models.Item).filter(models.Item.id == item_id).with_for_update().first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    if current.vendor_id != item.vendor_id:
        raise HTTPException(status_code=403, detail="You can only delete your own items")
    _detach_order_history_or_409(db, item)
    _delete_item_assets_and_row(db, item)
    db.commit()
    cache.feed_invalidate_all()
    cache.search_invalidate_all()
    cache.item_invalidate(item_id)
    cache.admin_stats_invalidate()
    return Response(status_code=204)

@app.put("/items/{item_id}", response_model=schemas.Item)
def update_item(
    item_id: int,
    name: str = Form(...),
    price: float = Form(...),
    size: str = Form(...),
    description: Optional[str] = Form(None),
    quantity_delta: Optional[int] = Form(None),
    db: Session = Depends(get_db),
    current: models.User = Depends(get_current_user)
):
    if not current or not current.is_vendor:
        raise HTTPException(status_code=403, detail="Vendor account required")
    # Lock the row before touching quantity: a vendor's edit form is diffed
    # against a possibly-stale snapshot (see quantity_delta below), so the
    # actual mutation must happen against the live, locked value.
    item = db.query(models.Item).filter(models.Item.id == item_id).with_for_update().first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    if current.vendor_id != item.vendor_id:
        raise HTTPException(status_code=403, detail="You can only edit your own items")

    name = validate_item_fields(name, description)

    item.name = name
    item.price = price
    item.size = size
    item.description = description
    # A delta, not an absolute value: the vendor's edit form was opened against
    # a snapshot of quantity that a concurrent sale may have since changed.
    # Applying "how much the vendor changed it by" to the current live value
    # (instead of overwriting with their stale absolute number) can't silently
    # resurrect stock a paying buyer already has a hold on.
    if quantity_delta is not None:
        if item.quantity + quantity_delta < 0:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot reduce quantity by {abs(quantity_delta)}: only {item.quantity} currently in stock",
            )
        _adjust_item_stock(db, item, quantity_delta, datetime.utcnow())

    db.commit()
    db.refresh(item)
    cache.feed_invalidate_all()
    cache.search_invalidate_all()
    cache.item_invalidate(item_id)
    return serialize_item(item)

@app.get("/wardrobe", response_model=List[schemas.Item])
def get_wardrobe(current: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current:
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = db.query(models.Wardrobe).filter(models.Wardrobe.user_id == current.id).order_by(models.Wardrobe.id.desc()).all()
    item_ids = [r.item_id for r in rows]
    if not item_ids:
        return []
    items = db.query(models.Item).options(
        defer(models.Item.embedding),
        selectinload(models.Item.images),
        selectinload(models.Item.vendor),
    ).filter(models.Item.id.in_(item_ids)).all()
    id_to_item = {i.id: i for i in items}
    # Silently drop items whose vendor has since become invisible (deactivated,
    # unverified, or no location), that have sold out, or that the vendor has
    # hidden (manually, or for exceeding the free item limit) — the buyer's
    # saved list just quietly shrinks; nothing is deleted, it just stops
    # rendering. Matches the is_hidden gate every other buyer-facing surface
    # already applies (feed, search, item detail, etc.) — wardrobe was the
    # one gap.
    return [
        serialize_item(id_to_item[iid]) for iid in item_ids
        if iid in id_to_item
        and not id_to_item[iid].is_hidden
        and id_to_item[iid].quantity > 0
        and (id_to_item[iid].vendor_id is None or _vendor_is_visible(id_to_item[iid].vendor))
    ]

@app.post("/wardrobe/{item_id}", status_code=204)
def add_wardrobe(item_id: int, current: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current:
        raise HTTPException(status_code=401, detail="Unauthorized")
    item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    if item.is_hidden or (item.vendor_id is not None and not _vendor_is_visible(item.vendor)):
        raise HTTPException(status_code=404, detail="Item not found")
    exists = db.query(models.Wardrobe).filter(models.Wardrobe.user_id == current.id, models.Wardrobe.item_id == item_id).first()
    if exists:
        return Response(status_code=204)
    row = models.Wardrobe(user_id=current.id, item_id=item_id)
    db.add(row)
    db.commit()
    cache.feed_invalidate_user(current.id)
    return Response(status_code=204)

@app.delete("/wardrobe/{item_id}", status_code=204)
def remove_wardrobe(item_id: int, current = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current:
        raise HTTPException(status_code=401, detail="Unauthorized")
    row = db.query(models.Wardrobe).filter(models.Wardrobe.user_id == current.id, models.Wardrobe.item_id == item_id).first()
    if not row:
        return Response(status_code=204)
    db.delete(row)
    db.commit()
    cache.feed_invalidate_user(current.id)
    return Response(status_code=204)

# ── Reports and vendor blocking ─────────────────────────────────────────────────
# Google Play's User Generated Content policy requires apps with UGC (vendor
# listings, here) to offer an in-app way to report objectionable content/
# vendors and to block them — "readily accessible", reviewed at submission.

@app.post("/reports", status_code=204)
@limiter.limit("20/minute")
def create_report(request: Request, body: schemas.ReportCreate, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    report = models.Report(reporter_user_id=current_user.id, reason=body.reason, note=body.note)
    if body.target_type == "item":
        item = db.query(models.Item).filter(models.Item.id == body.target_id).first()
        if not item:
            raise HTTPException(status_code=404, detail="Item not found")
        report.item_id = item.id
    else:
        vendor = db.query(models.Vendor).filter(models.Vendor.id == body.target_id).first()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor not found")
        report.vendor_id = vendor.id

    db.add(report)
    db.commit()
    return Response(status_code=204)

@app.post("/vendors/{vendor_id}/block", status_code=204)
def block_vendor(vendor_id: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    vendor = db.query(models.Vendor).filter(models.Vendor.id == vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    existing = (
        db.query(models.VendorBlock)
        .filter(models.VendorBlock.user_id == current_user.id, models.VendorBlock.vendor_id == vendor_id)
        .first()
    )
    if not existing:
        db.add(models.VendorBlock(user_id=current_user.id, vendor_id=vendor_id))
        db.commit()
        cache.feed_invalidate_user(current_user.id)
    return Response(status_code=204)

@app.delete("/vendors/{vendor_id}/block", status_code=204)
def unblock_vendor(vendor_id: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    row = (
        db.query(models.VendorBlock)
        .filter(models.VendorBlock.user_id == current_user.id, models.VendorBlock.vendor_id == vendor_id)
        .first()
    )
    if row:
        db.delete(row)
        db.commit()
        cache.feed_invalidate_user(current_user.id)
    return Response(status_code=204)

@app.get("/me/blocked-vendors", response_model=List[schemas.BlockedVendorOut])
def list_blocked_vendors(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = (
        db.query(models.VendorBlock)
        .options(selectinload(models.VendorBlock.vendor))
        .filter(models.VendorBlock.user_id == current_user.id)
        .order_by(models.VendorBlock.created_at.desc())
        .all()
    )
    return [
        schemas.BlockedVendorOut(vendor_id=r.vendor_id, vendor_name=r.vendor.name if r.vendor else "Unknown", blocked_at=r.created_at)
        for r in rows
    ]

@app.post("/vendors/{vendor_id}/follow", status_code=204)
def follow_vendor(vendor_id: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    vendor = db.query(models.Vendor).filter(models.Vendor.id == vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    existing = (
        db.query(models.VendorFollow)
        .filter(models.VendorFollow.user_id == current_user.id, models.VendorFollow.vendor_id == vendor_id)
        .first()
    )
    if not existing:
        db.add(models.VendorFollow(user_id=current_user.id, vendor_id=vendor_id))
        db.commit()
    return Response(status_code=204)

@app.delete("/vendors/{vendor_id}/follow", status_code=204)
def unfollow_vendor(vendor_id: int, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    row = (
        db.query(models.VendorFollow)
        .filter(models.VendorFollow.user_id == current_user.id, models.VendorFollow.vendor_id == vendor_id)
        .first()
    )
    if row:
        db.delete(row)
        db.commit()
    return Response(status_code=204)

@app.get("/me/followed-vendors", response_model=List[schemas.FollowedVendorOut])
def list_followed_vendors(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = (
        db.query(models.VendorFollow)
        .options(selectinload(models.VendorFollow.vendor))
        .filter(models.VendorFollow.user_id == current_user.id)
        .order_by(models.VendorFollow.created_at.desc())
        .all()
    )
    return [
        schemas.FollowedVendorOut(vendor_id=r.vendor_id, vendor_name=r.vendor.name if r.vendor else "Unknown", followed_at=r.created_at)
        for r in rows
    ]

@app.get("/notifications", response_model=List[schemas.NotificationOut])
def list_notifications(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = (
        db.query(models.Notification)
        .options(selectinload(models.Notification.vendor))
        .filter(models.Notification.user_id == current_user.id)
        .order_by(models.Notification.created_at.desc())
        .limit(50)
        .all()
    )
    return [
        schemas.NotificationOut(
            id=r.id,
            message=r.message,
            vendor_id=r.vendor_id,
            vendor_name=r.vendor.name if r.vendor else None,
            created_at=r.created_at,
            read_at=r.read_at,
        )
        for r in rows
    ]

@app.post("/notifications/mark-all-read", status_code=204)
def mark_all_notifications_read(current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    now = datetime.utcnow()
    (
        db.query(models.Notification)
        .filter(models.Notification.user_id == current_user.id, models.Notification.read_at.is_(None))
        .update({"read_at": now}, synchronize_session=False)
    )
    db.commit()
    return Response(status_code=204)

@app.post("/me/push-token", status_code=204)
def register_push_token(body: schemas.PushTokenIn, current_user = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")
    existing = db.query(models.PushToken).filter(models.PushToken.token == body.token).first()
    if existing:
        existing.user_id = current_user.id
    else:
        db.add(models.PushToken(user_id=current_user.id, token=body.token))
    db.commit()
    return Response(status_code=204)

@app.post("/admin/push-messages", response_model=schemas.AdminPushMessageOut)
def admin_send_push_message(
    body: schemas.AdminPushMessageIn,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin),
):
    """Admin-authored custom push — distinct from the vendor-follow digest
    sweep above, which only ever sends its own fixed message. Every push
    also gets an in-app Notification row so it shows up in /notifications
    too, not just as a phone banner."""
    title = body.title.strip()
    message = body.body.strip()
    if not title or not message:
        raise HTTPException(status_code=400, detail="Title and message are required")

    query = db.query(models.User.id).filter(models.User.is_deleted == False)
    if body.audience == "vendors":
        query = query.filter(models.User.is_vendor == True)
    elif body.audience == "users":
        query = query.filter(models.User.is_vendor == False)
    elif body.audience == "specific":
        if not body.user_id:
            raise HTTPException(status_code=400, detail="user_id is required for the 'specific' audience")
        query = query.filter(models.User.id == body.user_id)

    user_ids = [row[0] for row in query.all()]
    if not user_ids:
        raise HTTPException(status_code=404, detail="No matching users")

    for uid in user_ids:
        db.add(models.Notification(user_id=uid, vendor_id=None, message=message))
    db.commit()

    tokens = [
        row[0] for row in
        db.query(models.PushToken.token).filter(models.PushToken.user_id.in_(user_ids)).all()
    ]
    for token in tokens:
        push.send_push(token, title, message)

    return schemas.AdminPushMessageOut(recipients=len(user_ids), devices_pushed=len(tokens))

# ── Item view tracking ─────────────────────────────────────────────────────────

@app.get("/vendors/{name}/views")
def get_vendor_view_summary(name: str, current_user: Optional[models.User] = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    vendor = db.query(models.Vendor).filter(func.lower(models.Vendor.name) == name.lower()).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    if not current_user.is_admin and current_user.vendor_id != vendor.id:
        raise HTTPException(status_code=403, detail="Access denied")

    if not current_user.is_admin and not vendor_premium.is_vendor_premium(db, vendor.id):
        raise HTTPException(status_code=403, detail={
            "message": "View stats are a Premium feature.",
            "code": "premium_required",
        })

    item_ids = [row.id for row in db.query(models.Item.id).filter(models.Item.vendor_id == vendor.id).all()]
    if not item_ids:
        return {}

    now = datetime.utcnow()
    cutoff_7 = now - timedelta(days=7)
    cutoff_30 = now - timedelta(days=30)

    rows_7 = (
        db.query(models.ItemView.item_id, func.count(models.ItemView.id).label('cnt'))
        .filter(models.ItemView.item_id.in_(item_ids), models.ItemView.viewed_at >= cutoff_7)
        .group_by(models.ItemView.item_id).all()
    )
    rows_30 = (
        db.query(models.ItemView.item_id, func.count(models.ItemView.id).label('cnt'))
        .filter(models.ItemView.item_id.in_(item_ids), models.ItemView.viewed_at >= cutoff_30)
        .group_by(models.ItemView.item_id).all()
    )

    stats_7 = {row.item_id: row.cnt for row in rows_7}
    stats_30 = {row.item_id: row.cnt for row in rows_30}

    return {
        str(iid): {"last_7_days": stats_7.get(iid, 0), "last_30_days": stats_30.get(iid, 0)}
        for iid in item_ids
    }



@app.post("/items/{item_id}/view", status_code=204)
def record_item_view(item_id: int, current_user: Optional[models.User] = Depends(get_current_user), db: Session = Depends(get_db)):
    item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    if current_user:
        cutoff = datetime.utcnow() - timedelta(minutes=30)
        recent = db.query(models.ItemView).filter(
            models.ItemView.item_id == item_id,
            models.ItemView.user_id == current_user.id,
            models.ItemView.viewed_at >= cutoff,
        ).first()
        if recent:
            return Response(status_code=204)

    db.add(models.ItemView(item_id=item_id, user_id=current_user.id if current_user else None))
    db.commit()
    return Response(status_code=204)


@app.get("/items/{item_id}/views", response_model=schemas.ItemViewStats)
def get_item_view_stats(item_id: int, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # Only the item's vendor or an admin can read view stats
    if not current_user.is_admin:
        if not current_user.vendor_id or current_user.vendor_id != item.vendor_id:
            raise HTTPException(status_code=403, detail="Access denied")
        if not vendor_premium.is_vendor_premium(db, item.vendor_id):
            raise HTTPException(status_code=403, detail={
                "message": "View stats are a Premium feature.",
                "code": "premium_required",
            })

    now = datetime.utcnow()
    cutoff_7 = now - timedelta(days=7)
    cutoff_30 = now - timedelta(days=30)

    base = db.query(models.ItemView).filter(models.ItemView.item_id == item_id)
    total = base.count()
    last_7 = base.filter(models.ItemView.viewed_at >= cutoff_7).count()
    last_30 = base.filter(models.ItemView.viewed_at >= cutoff_30).count()

    daily_rows = db.execute(
        text("""
            SELECT DATE(viewed_at) AS day, COUNT(*) AS cnt
            FROM item_views
            WHERE item_id = :item_id AND viewed_at >= :cutoff
            GROUP BY DATE(viewed_at)
            ORDER BY day DESC
        """),
        {"item_id": item_id, "cutoff": cutoff_30},
    ).fetchall()

    daily = [schemas.DailyViewCount(date=str(row.day), count=row.cnt) for row in daily_rows]

    return schemas.ItemViewStats(total=total, last_7_days=last_7, last_30_days=last_30, daily=daily)


# ── Wardrobe save tracking ──────────────────────────────────────────────────────
# Wardrobe rows are a toggle (add/remove), not an append-only log like item_views —
# a removed save leaves no history — so the only meaningful stat is how many users
# currently have the item saved, not a time-windowed event count.

@app.get("/vendors/{name}/wardrobe-saves")
def get_vendor_wardrobe_save_summary(name: str, current_user: Optional[models.User] = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    vendor = db.query(models.Vendor).filter(func.lower(models.Vendor.name) == name.lower()).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")

    if not current_user.is_admin and current_user.vendor_id != vendor.id:
        raise HTTPException(status_code=403, detail="Access denied")

    if not current_user.is_admin and not vendor_premium.is_vendor_premium(db, vendor.id):
        raise HTTPException(status_code=403, detail={
            "message": "Wardrobe save stats are a Premium feature.",
            "code": "premium_required",
        })

    item_ids = [row.id for row in db.query(models.Item.id).filter(models.Item.vendor_id == vendor.id).all()]
    if not item_ids:
        return {}

    rows = (
        db.query(models.Wardrobe.item_id, func.count(models.Wardrobe.id).label('cnt'))
        .filter(models.Wardrobe.item_id.in_(item_ids))
        .group_by(models.Wardrobe.item_id).all()
    )
    counts = {row.item_id: row.cnt for row in rows}

    return {str(iid): counts.get(iid, 0) for iid in item_ids}


@app.get("/items/{item_id}/wardrobe-saves", response_model=schemas.WardrobeSaveStats)
def get_item_wardrobe_save_stats(item_id: int, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user:
        raise HTTPException(status_code=401, detail="Unauthorized")

    item = db.query(models.Item).filter(models.Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # Only the item's vendor or an admin can read save stats
    if not current_user.is_admin:
        if not current_user.vendor_id or current_user.vendor_id != item.vendor_id:
            raise HTTPException(status_code=403, detail="Access denied")
        if not vendor_premium.is_vendor_premium(db, item.vendor_id):
            raise HTTPException(status_code=403, detail={
                "message": "Wardrobe save stats are a Premium feature.",
                "code": "premium_required",
            })

    total = db.query(models.Wardrobe).filter(models.Wardrobe.item_id == item_id).count()

    return schemas.WardrobeSaveStats(total=total)


# ── Admin endpoints ────────────────────────────────────────────────────────────

@app.get("/admin/stats", response_model=schemas.AdminStats)
def admin_stats(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin),
):
    # Only the unfiltered (all-time) call is cached — a date-filtered view is
    # an admin drilling into a specific period, not the hot default load.
    filtered = start_date is not None or end_date is not None
    if not filtered:
        cached = cache.admin_stats_get()
        if cached is not None:
            return cached

    # Commission is only "earned" once a checkout actually paid — orders sitting
    # in "pending" (payment not yet completed) or "cancelled" (failed/refunded)
    # never converted into real revenue.
    commission_q = db.query(func.coalesce(func.sum(models.Order.commission_amount), 0.0)).filter(
        models.Order.status.notin_(["pending", "cancelled"])
    )
    premium_q = db.query(func.coalesce(func.sum(models.VendorSubscription.amount), 0.0)).filter(
        models.VendorSubscription.status == "successful"
    )
    if start_date is not None:
        start_dt = datetime.combine(start_date, datetime.min.time())
        commission_q = commission_q.filter(models.Order.created_at >= start_dt)
        premium_q = premium_q.filter(models.VendorSubscription.created_at >= start_dt)
    if end_date is not None:
        end_dt = datetime.combine(end_date, datetime.max.time())
        commission_q = commission_q.filter(models.Order.created_at <= end_dt)
        premium_q = premium_q.filter(models.VendorSubscription.created_at <= end_dt)

    commission_earnings = commission_q.scalar()
    premium_earnings = premium_q.scalar()
    # The wallet ledger is a running balance, not a period figure — stays
    # all-time regardless of start_date/end_date so it keeps meaning "what's
    # currently owed to vendors," not "net wallet movement in this window."
    wallet_balance = db.query(func.coalesce(func.sum(models.VendorWalletTransaction.amount), 0.0)).scalar()
    result = schemas.AdminStats(
        total_users=db.query(models.User).count(),
        total_vendors=db.query(models.Vendor).count(),
        total_items=db.query(models.Item).count(),
        total_wardrobe_saves=db.query(models.Wardrobe).count(),
        active_vendors=db.query(models.Vendor).filter(models.Vendor.is_active == True).count(),
        inactive_vendors=db.query(models.Vendor).filter(models.Vendor.is_active == False).count(),
        total_commission_earnings=commission_earnings,
        total_premium_earnings=premium_earnings,
        total_platform_earnings=commission_earnings + premium_earnings,
        total_vendor_wallet_balance=wallet_balance,
    )
    if not filtered:
        cache.admin_stats_set(result)
    return result

@app.get("/admin/vendor-wallets", response_model=List[schemas.AdminVendorWallet])
def admin_vendor_wallets(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Per-vendor breakdown backing the "Total Current Vendor Wallet
    Balances" stat card — only vendors with at least one wallet transaction
    are listed (a vendor who's never sold anything trivially has a balance
    of 0, and isn't useful clutter here)."""
    balance_expr = func.coalesce(func.sum(models.VendorWalletTransaction.amount), 0.0)
    rows = (
        db.query(models.VendorWalletTransaction.vendor_id, models.Vendor.name, balance_expr.label("balance"))
        .join(models.Vendor, models.Vendor.id == models.VendorWalletTransaction.vendor_id)
        .group_by(models.VendorWalletTransaction.vendor_id, models.Vendor.name)
        .order_by(balance_expr.desc())
        .all()
    )
    pending_vendor_ids = {
        row.vendor_id for row in db.query(models.VendorWithdrawal.vendor_id)
        .filter(models.VendorWithdrawal.status.in_(("pending_approval", "processing")))
        .all()
    }
    return [
        schemas.AdminVendorWallet(
            vendor_id=r.vendor_id,
            vendor_name=r.name,
            balance=r.balance,
            has_pending_withdrawal=r.vendor_id in pending_vendor_ids,
        )
        for r in rows
    ]

@app.get("/admin/premium-vendors", response_model=List[schemas.AdminPremiumVendor])
def admin_premium_vendors(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Per-vendor breakdown backing the "Premium Subscription Earnings" stat
    card — only vendors currently premium are listed (the latest expires_at
    among their "successful" subscriptions, same source of truth as
    vendor_premium.get_active_subscription(), must still be in the future).
    Soonest-expiring first, so an admin can see who's about to lapse."""
    max_expires = func.max(models.VendorSubscription.expires_at)
    rows = (
        db.query(models.VendorSubscription.vendor_id, models.Vendor.name, max_expires.label("expires_at"))
        .join(models.Vendor, models.Vendor.id == models.VendorSubscription.vendor_id)
        .filter(models.VendorSubscription.status == "successful")
        .group_by(models.VendorSubscription.vendor_id, models.Vendor.name)
        .having(max_expires > datetime.utcnow())
        .order_by(max_expires.asc())
        .all()
    )
    return [
        schemas.AdminPremiumVendor(vendor_id=r.vendor_id, vendor_name=r.name, expires_at=r.expires_at)
        for r in rows
    ]

@app.get("/admin/users", response_model=List[schemas.AdminUser])
def admin_list_users(
    skip: int = 0,
    limit: int = 50,
    q: Optional[str] = None,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    query = db.query(models.User).options(joinedload(models.User.vendor))
    if q:
        query = query.filter(models.User.email.ilike(f"%{q}%"))
    users = (
        query
        .order_by(models.User.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [
        schemas.AdminUser(
            id=u.id, email=u.email, is_vendor=u.is_vendor,
            is_admin=u.is_admin, vendor_name=u.vendor.name if u.vendor else None
        )
        for u in users
    ]

def _vendor_item_counts(db: Session, vendor_ids: list):
    if not vendor_ids:
        return {}
    rows = (
        db.query(models.Item.vendor_id, func.count(models.Item.id))
        .filter(models.Item.vendor_id.in_(vendor_ids))
        .group_by(models.Item.vendor_id)
        .all()
    )
    return dict(rows)

@app.get("/admin/vendors", response_model=List[schemas.AdminVendor])
def admin_list_vendors(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendors = (db.query(models.Vendor)
        .order_by(models.Vendor.is_pinned.desc(), models.Vendor.id.desc())
        .all())
    counts = _vendor_item_counts(db, [v.id for v in vendors])
    return [
        schemas.AdminVendor(
            id=v.id, name=v.name, whatsapp=v.whatsapp,
            is_active=v.is_active, is_pinned=v.is_pinned,
            email_verified_at=v.email_verified_at, phone_verified_at=v.phone_verified_at,
            item_count=counts.get(v.id, 0)
        )
        for v in vendors
    ]

@app.get("/admin/vendors/unverified", response_model=List[schemas.AdminVendor])
def admin_list_unverified_vendors(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendors = (db.query(models.Vendor)
        .filter(
            models.Vendor.is_active == True,
            models.Vendor.email_verified_at.is_(None),
            models.Vendor.phone_verified_at.is_(None),
        )
        .order_by(models.Vendor.id.desc())
        .all())
    counts = _vendor_item_counts(db, [v.id for v in vendors])
    return [
        schemas.AdminVendor(
            id=v.id, name=v.name, whatsapp=v.whatsapp,
            is_active=v.is_active, is_pinned=v.is_pinned,
            email_verified_at=v.email_verified_at, phone_verified_at=v.phone_verified_at,
            item_count=counts.get(v.id, 0)
        )
        for v in vendors
    ]

@app.get("/admin/vendors/verification-export")
def admin_export_vendor_verification(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendors = (db.query(models.Vendor)
        .filter(models.Vendor.is_active == True)
        .order_by(models.Vendor.id)
        .all())

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["vendor_id", "vendor_name", "email", "confirm_link", "note"])

    for v in vendors:
        user = (db.query(models.User)
            .filter(models.User.vendor_id == v.id, models.User.is_vendor == True)
            .order_by(models.User.id.asc())
            .first())
        if not user or not user.email:
            writer.writerow([v.id, v.name, "", "", "SKIPPED - no vendor login/email on file"])
            continue
        token = vendor_verify.make_vendor_verify_token(v.id, channel="email")
        link = f"{settings.FRONTEND_BASE_URL}/vendor/{quote(v.name)}?verify={token}"
        writer.writerow([v.id, v.name, user.email, link, ""])

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=vendor_verification_export.csv"},
    )

@app.get("/admin/vendors/sms-verification-export")
def admin_export_vendor_sms_verification(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendors = (db.query(models.Vendor)
        .filter(models.Vendor.is_active == True)
        .filter(models.Vendor.phone_verified_at.is_(None))
        .order_by(models.Vendor.id)
        .all())

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["vendor_id", "vendor_name", "whatsapp", "short_link", "note"])

    # Generate all codes in memory and commit once at the end — doing a
    # collision-check query + insert + commit per vendor (as this used to)
    # means one DB round trip per vendor, which timed out past ~502 Bad
    # Gateway territory once there were a few hundred vendors to process.
    # secrets.token_urlsafe(6) has ~2^48 possible values, so a Python-side
    # set is more than enough to guarantee uniqueness within one batch.
    used_codes = set()
    new_links = []
    rows = []

    for v in vendors:
        if not v.whatsapp:
            rows.append([v.id, v.name, "", "", "SKIPPED - no phone number on file"])
            continue
        token = vendor_verify.make_vendor_verify_token(v.id, channel="sms")
        code = secrets.token_urlsafe(6)
        while code in used_codes:
            code = secrets.token_urlsafe(6)
        used_codes.add(code)
        new_links.append(models.ShortLink(code=code, vendor_id=v.id, token=token))
        short_link = f"{settings.BACKEND_BASE_URL}/s/{code}"
        rows.append([v.id, v.name, v.whatsapp, short_link, ""])

    db.add_all(new_links)
    db.commit()

    for row in rows:
        writer.writerow(row)

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=vendor_sms_verification_export.csv"},
    )

@app.get("/s/{code}")
def resolve_short_link(code: str, db: Session = Depends(get_db)):
    link = db.query(models.ShortLink).filter(models.ShortLink.code == code).first()
    if not link:
        return RedirectResponse(url=settings.FRONTEND_BASE_URL)
    vendor = db.query(models.Vendor).filter(models.Vendor.id == link.vendor_id).first()
    name = vendor.name if vendor else ""
    return RedirectResponse(url=f"{settings.FRONTEND_BASE_URL}/vendor/{quote(name)}?verify={link.token}")

@app.post("/admin/vendors/deactivate-bulk", response_model=List[schemas.AdminVendor])
def admin_deactivate_vendors_bulk(body: schemas.BulkVendorIds, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendors = db.query(models.Vendor).filter(models.Vendor.id.in_(body.vendor_ids)).all()
    if not vendors:
        raise HTTPException(status_code=404, detail="No matching vendors found")
    for v in vendors:
        v.is_active = False
    db.commit()
    cache.feed_invalidate_all()
    cache.search_invalidate_all()
    cache.admin_stats_invalidate()
    for v in vendors:
        db.refresh(v)
    return [
        schemas.AdminVendor(
            id=v.id, name=v.name, whatsapp=v.whatsapp,
            is_active=v.is_active, is_pinned=v.is_pinned,
            email_verified_at=v.email_verified_at, phone_verified_at=v.phone_verified_at,
            item_count=db.query(models.Item).filter(models.Item.vendor_id == v.id).count()
        )
        for v in vendors
    ]

@app.get("/admin/reports", response_model=List[schemas.ReportOut])
def admin_list_reports(status: Optional[str] = None, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    query = db.query(models.Report).options(
        selectinload(models.Report.item), selectinload(models.Report.vendor)
    )
    if status:
        query = query.filter(models.Report.status == status)
    # Open reports first (the ones needing action), newest of each group first.
    reports = query.order_by((models.Report.status == "open").desc(), models.Report.created_at.desc()).all()

    reporter_ids = {r.reporter_user_id for r in reports if r.reporter_user_id}
    reporters = {
        u.id: u.email for u in db.query(models.User).filter(models.User.id.in_(reporter_ids)).all()
    } if reporter_ids else {}

    return [
        schemas.ReportOut(
            id=r.id,
            target_type="item" if r.item_id else "vendor",
            item_id=r.item_id, item_name=r.item.name if r.item else None,
            vendor_id=r.vendor_id if r.vendor_id else (r.item.vendor_id if r.item else None),
            vendor_name=(r.vendor.name if r.vendor else (r.item.vendor.name if r.item and r.item.vendor else None)),
            reason=r.reason, note=r.note, status=r.status, created_at=r.created_at,
            reporter_email=reporters.get(r.reporter_user_id),
        )
        for r in reports
    ]

@app.patch("/admin/reports/{report_id}", response_model=schemas.ReportOut)
def admin_update_report(report_id: int, body: schemas.ReportStatusUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(require_admin)):
    report = db.query(models.Report).options(
        selectinload(models.Report.item), selectinload(models.Report.vendor)
    ).filter(models.Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    report.status = body.status
    report.reviewed_at = datetime.utcnow()
    report.reviewed_by_user_id = current_user.id
    db.commit()
    db.refresh(report)
    return schemas.ReportOut(
        id=report.id,
        target_type="item" if report.item_id else "vendor",
        item_id=report.item_id, item_name=report.item.name if report.item else None,
        vendor_id=report.vendor_id if report.vendor_id else (report.item.vendor_id if report.item else None),
        vendor_name=(report.vendor.name if report.vendor else (report.item.vendor.name if report.item and report.item.vendor else None)),
        reason=report.reason, note=report.note, status=report.status, created_at=report.created_at,
        reporter_email=None,
    )

@app.post("/vendors/verify", response_model=schemas.VendorVerifyResponse)
@limiter.limit("20/minute")
def confirm_vendor_verification(request: Request, body: schemas.VendorVerifyRequest, db: Session = Depends(get_db)):
    result = vendor_verify.decode_vendor_verify_token(body.token)
    if result["status"] != "ok":
        return schemas.VendorVerifyResponse(status=result["status"], channel=result["channel"])

    vendor = db.query(models.Vendor).filter(models.Vendor.id == result["vendor_id"]).first()
    if not vendor:
        return schemas.VendorVerifyResponse(status="invalid")

    if result["channel"] == "sms":
        if not vendor.phone_verified_at:
            vendor.phone_verified_at = datetime.utcnow()
            db.commit()
    else:
        if not vendor.email_verified_at:
            vendor.email_verified_at = datetime.utcnow()
            db.commit()

    return schemas.VendorVerifyResponse(status="confirmed", vendor_name=vendor.name)

@app.post("/vendors/verify/location", response_model=schemas.VendorVerifyResponse)
@limiter.limit("20/minute")
def update_vendor_verification_location(request: Request, body: schemas.VendorVerifyLocationRequest, db: Session = Depends(get_db)):
    result = vendor_verify.decode_vendor_verify_token(body.token)
    if result["status"] != "ok":
        return schemas.VendorVerifyResponse(status=result["status"], channel=result["channel"])

    vendor = db.query(models.Vendor).filter(models.Vendor.id == result["vendor_id"]).first()
    if not vendor:
        return schemas.VendorVerifyResponse(status="invalid")

    vendor.location = body.location.strip()
    db.commit()

    return schemas.VendorVerifyResponse(status="confirmed", vendor_name=vendor.name)

@app.get("/admin/items", response_model=List[schemas.AdminItem])
def admin_list_items(
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    items = (
        db.query(models.Item)
        .options(
            defer(models.Item.embedding),
            selectinload(models.Item.images),
            selectinload(models.Item.vendor),
        )
        .filter(models.Item.quantity > 0)
        .order_by(models.Item.id.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    result = []
    for item in items:
        primary = next((img for img in item.images if img.is_primary), None) if item.images else None
        result.append(schemas.AdminItem(
            id=item.id, name=item.name, price=item.price, size=item.size,
            market=item.market,
            image_path=(primary.image_path if primary else item.image_path) or '',
            item_type=item.item_type,
            vendor_name=item.vendor.name if item.vendor else None
        ))
    return result

@app.patch("/admin/vendors/{vendor_id}/toggle", response_model=schemas.AdminVendor)
def admin_toggle_vendor(vendor_id: int, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendor = db.query(models.Vendor).filter(models.Vendor.id == vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")
    vendor.is_active = not vendor.is_active
    db.commit()
    db.refresh(vendor)
    cache.feed_invalidate_all()
    cache.search_invalidate_all()
    cache.admin_stats_invalidate()
    if not vendor.is_active:
        # Per-item cache (ITEM_TTL = 1hr) isn't touched by the invalidations
        # above — bust it too so a cached "visible" item-detail response
        # can't keep being served after the vendor goes invisible.
        for item in vendor.items:
            cache.item_invalidate(item.id)
    return schemas.AdminVendor(
        id=vendor.id, name=vendor.name, whatsapp=vendor.whatsapp,
        is_active=vendor.is_active, is_pinned=vendor.is_pinned,
        email_verified_at=vendor.email_verified_at, phone_verified_at=vendor.phone_verified_at,
        item_count=db.query(models.Item).filter(models.Item.vendor_id == vendor.id).count()
    )

@app.patch("/admin/vendors/{vendor_id}/pin", response_model=schemas.AdminVendor)
def admin_pin_vendor(vendor_id: int, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    vendor = db.query(models.Vendor).filter(models.Vendor.id == vendor_id).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Vendor not found")
    if not vendor.is_pinned:
        pinned_count = db.query(models.Vendor).filter(models.Vendor.is_pinned == True).count()
        if pinned_count >= 5:
            raise HTTPException(status_code=400, detail="Maximum of 5 vendors can be pinned")
    vendor.is_pinned = not vendor.is_pinned
    db.commit()
    db.refresh(vendor)
    return schemas.AdminVendor(
        id=vendor.id, name=vendor.name, whatsapp=vendor.whatsapp,
        is_active=vendor.is_active, is_pinned=vendor.is_pinned,
        email_verified_at=vendor.email_verified_at, phone_verified_at=vendor.phone_verified_at,
        item_count=db.query(models.Item).filter(models.Item.vendor_id == vendor.id).count()
    )

@app.patch("/admin/features/promo_10k")
def admin_toggle_promo(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    setting = db.query(models.AppSetting).filter(models.AppSetting.key == "promo_10k_enabled").first()
    if not setting:
        setting = models.AppSetting(key="promo_10k_enabled", value_bool=True)
        db.add(setting)
    else:
        setting.value_bool = not setting.value_bool
    db.commit()
    db.refresh(setting)
    return {"promo_10k_enabled": setting.value_bool}

@app.delete("/admin/items/{item_id}", status_code=204)
def admin_delete_item(item_id: int, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    # Locked so a concurrent checkout can't be mid-reservation against this
    # item while we detach its order history and delete it out from under it.
    item = db.query(models.Item).filter(models.Item.id == item_id).with_for_update().first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    _detach_order_history_or_409(db, item)
    _delete_item_assets_and_row(db, item)
    db.commit()
    cache.feed_invalidate_all()
    cache.search_invalidate_all()
    cache.item_invalidate(item_id)
    cache.admin_stats_invalidate()
    return Response(status_code=204)

@app.get("/admin/visual-clusters", response_model=List[schemas.VisualCluster])
def admin_get_clusters(skip: int = 0, limit: int = 20, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Returns discovered visual clusters for the library, paginated."""
    return db.query(models.VisualCluster).order_by(models.VisualCluster.id.desc()).offset(skip).limit(limit).all()

@app.post("/admin/visual-clusters/create", response_model=schemas.VisualCluster)
def admin_create_manual_cluster(
    data: schemas.ManualClusterCreate,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    """Creates a manual cluster by averaging the embeddings of the provided item IDs."""
    import numpy as np
    items = (
        db.query(models.Item)
        .filter(models.Item.id.in_(data.item_ids), models.Item.embedding.isnot(None))
        .all()
    )
    if not items:
        raise HTTPException(status_code=400, detail="None of the provided items have embeddings")

    centroid = np.mean([list(item.embedding) for item in items], axis=0).tolist()
    found_ids = [item.id for item in items]
    cluster = models.VisualCluster(
        ai_label=f"manual:{data.name}",
        custom_name=data.name,
        centroid_embedding=centroid,
        sample_item_ids=json.dumps(found_ids[:3])
    )
    db.add(cluster)
    db.commit()
    db.refresh(cluster)
    return cluster

@app.patch("/admin/visual-clusters/{cluster_id}", response_model=schemas.VisualCluster)
def admin_update_cluster(
    cluster_id: int,
    data: schemas.VisualClusterUpdate,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    """Updates a cluster's custom name."""
    vc = db.query(models.VisualCluster).filter(models.VisualCluster.id == cluster_id).first()
    if not vc:
        raise HTTPException(status_code=404, detail="Cluster not found")

    vc.custom_name = data.custom_name
    db.commit()
    db.refresh(vc)
    return vc

@app.get("/admin/visual-clusters/{cluster_id}/items", response_model=List[schemas.Item])
def admin_get_cluster_items(cluster_id: int, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Returns all items matching a cluster's DNA (for the horizontal preview)."""
    vc = db.query(models.VisualCluster).filter(models.VisualCluster.id == cluster_id).first()
    if not vc or vc.centroid_embedding is None:
        raise HTTPException(status_code=404, detail="Cluster not found")
        
    centroid_str = "[" + ",".join(str(x) for x in vc.centroid_embedding) + "]"
    items = (
        db.query(models.Item)
        .options(defer(models.Item.embedding), selectinload(models.Item.images), selectinload(models.Item.vendor))
        .filter(models.Item.embedding.isnot(None))
        .order_by(text(f"embedding <=> '{centroid_str}'::vector"))
        .limit(8)
        .all()
    )
    return [serialize_item(i) for i in items]

@app.get("/admin/outfit-styles", response_model=List[schemas.StyleCategory])
def admin_get_styles(db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Returns all style aesthetics for management."""
    return db.query(models.StyleCategory).order_by(models.StyleCategory.is_approved.asc(), models.StyleCategory.id.desc()).all()

@app.post("/admin/outfit-styles/create", response_model=schemas.StyleCategory)
def admin_create_style(
    data: schemas.StyleCategoryBase, 
    db: Session = Depends(get_db), 
    _: models.User = Depends(require_admin)
):
    """Creates a new curated style aesthetic."""
    new_style = models.StyleCategory(
        name=data.name,
        slug=data.slug,
        description=data.description,
        is_approved=True,
        sample_item_ids=data.sample_item_ids,
        cover_image_path=data.cover_image_path,
        cover_cloudinary_id=data.cover_cloudinary_id,
        top_cluster_id=data.top_cluster_id,
        bottom_cluster_id=data.bottom_cluster_id,
        accessory_cluster_id=data.accessory_cluster_id
    )
    db.add(new_style)
    db.commit()
    db.refresh(new_style)
    return new_style

@app.post("/admin/outfit-styles/{style_id}/approve", response_model=schemas.StyleCategory)
def approve_style(
    style_id: int, 
    data: schemas.StyleCategoryBase, 
    db: Session = Depends(get_db), 
    _: models.User = Depends(require_admin)
):
    style = db.query(models.StyleCategory).filter(models.StyleCategory.id == style_id).first()
    if not style:
        raise HTTPException(status_code=404, detail="Style not found")
    
    style.name = data.name
    style.slug = data.slug
    style.description = data.description
    style.is_approved = True
    style.sample_item_ids = data.sample_item_ids
    style.cover_image_path = data.cover_image_path
    style.cover_cloudinary_id = data.cover_cloudinary_id
    style.top_cluster_id = data.top_cluster_id
    style.bottom_cluster_id = data.bottom_cluster_id
    style.accessory_cluster_id = data.accessory_cluster_id
    
    db.commit()
    db.refresh(style)
    return style

@app.post("/admin/outfit-styles/upload-cover")
async def upload_style_cover(
    file: UploadFile = File(...),
    _: models.User = Depends(require_admin)
):
    """Uploads an image to R2 (with a Cloudinary backup) for use as a style aesthetic cover."""
    try:
        content = await file.read()
        loop = asyncio.get_event_loop()
        image_url = await loop.run_in_executor(None, storage.upload_image, content, "styles")
        public_id = await loop.run_in_executor(
            None, cloudinary_backup, content, "thrifter_styles", "style cover"
        )
        return {
            "image_path": image_url,
            "cloudinary_public_id": public_id
        }
    except Exception as e:
        logger.error(f"Style cover upload failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/admin/outfit-styles/{style_id}", status_code=204)
def admin_delete_style(style_id: int, db: Session = Depends(get_db), _: models.User = Depends(require_admin)):
    """Deletes a curated style aesthetic."""
    style = db.query(models.StyleCategory).filter(models.StyleCategory.id == style_id).first()
    if not style:
        raise HTTPException(status_code=404, detail="Style not found")
    db.delete(style)
    db.commit()
    return Response(status_code=204)

@app.post("/admin/outfit-styles/discover")
def trigger_style_discovery(background_tasks: BackgroundTasks, _: models.User = Depends(require_admin)):
    """Triggers the style discovery background task manually."""
    background_tasks.add_task(_run_style_discovery_task)
    return {"message": "Style discovery started in background"}


# ─── Demand Board ─────────────────────────────────────────────────────────────

@app.post("/demand", status_code=201)
def create_demand_entry(
    entry: schemas.DemandEntryCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Login required to submit a demand entry")
    new_entry = models.DemandEntry(
        user_id=current_user.id,
        item_name=entry.item_name,
        price=entry.price,
        description=entry.description,
    )
    db.add(new_entry)
    db.commit()
    return {"message": "Entry submitted and pending approval"}


@app.get("/demand")
def list_demand_entries(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    base = cache.demand_get()

    if base is None:
        expiry_cutoff = datetime.utcnow() - timedelta(weeks=3)

        vote_agg = (
            db.query(
                models.DemandVote.entry_id.label("entry_id"),
                func.sum(case((models.DemandVote.vote_type == "up", 1), else_=0)).label("upvotes"),
                func.sum(case((models.DemandVote.vote_type == "down", 1), else_=0)).label("downvotes"),
            )
            .group_by(models.DemandVote.entry_id)
            .subquery()
        )

        rows = (
            db.query(
                models.DemandEntry,
                func.coalesce(vote_agg.c.upvotes, 0).label("upvotes"),
                func.coalesce(vote_agg.c.downvotes, 0).label("downvotes"),
            )
            .outerjoin(vote_agg, models.DemandEntry.id == vote_agg.c.entry_id)
            .filter(
                models.DemandEntry.status == "approved",
                models.DemandEntry.last_interacted_at > expiry_cutoff,
            )
            .order_by(
                (func.coalesce(vote_agg.c.upvotes, 0) - func.coalesce(vote_agg.c.downvotes, 0)).desc()
            )
            .all()
        )

        base = [
            {
                "id": entry.id,
                "item_name": entry.item_name,
                "price": entry.price,
                "description": entry.description,
                "status": entry.status,
                "created_at": entry.created_at,
                "upvotes": int(upvotes),
                "downvotes": int(downvotes),
                "score": int(upvotes) - int(downvotes),
            }
            for entry, upvotes, downvotes in rows
        ]
        cache.demand_set(base)

    if not current_user:
        return [{**r, "user_vote": None} for r in base]

    entry_ids = [r["id"] for r in base]
    user_votes = {
        v.entry_id: v.vote_type
        for v in db.query(models.DemandVote).filter(
            models.DemandVote.user_id == current_user.id,
            models.DemandVote.entry_id.in_(entry_ids),
        ).all()
    } if entry_ids else {}

    return [{**r, "user_vote": user_votes.get(r["id"])} for r in base]


@app.post("/demand/{entry_id}/vote")
def vote_demand_entry(
    entry_id: int,
    vote: schemas.DemandVoteRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Login required to vote")
    entry = db.query(models.DemandEntry).filter(
        models.DemandEntry.id == entry_id,
        models.DemandEntry.status == "approved"
    ).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    existing = db.query(models.DemandVote).filter_by(
        user_id=current_user.id, entry_id=entry_id
    ).first()
    if existing:
        if existing.vote_type == vote.vote_type:
            db.delete(existing)
        else:
            existing.vote_type = vote.vote_type
    else:
        db.add(models.DemandVote(
            user_id=current_user.id,
            entry_id=entry_id,
            vote_type=vote.vote_type
        ))
    entry.last_interacted_at = datetime.utcnow()
    db.commit()
    return {"message": "Vote recorded"}


@app.delete("/demand/{entry_id}/vote")
def remove_demand_vote(
    entry_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not current_user:
        raise HTTPException(status_code=401, detail="Login required")
    existing = db.query(models.DemandVote).filter_by(
        user_id=current_user.id, entry_id=entry_id
    ).first()
    if not existing:
        raise HTTPException(status_code=404, detail="No vote found")
    db.delete(existing)
    db.commit()
    return {"message": "Vote removed"}


@app.get("/admin/demand/pending")
def admin_demand_pending(
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    entries = (
        db.query(models.DemandEntry)
        .options(joinedload(models.DemandEntry.user))
        .filter(models.DemandEntry.status == "pending")
        .order_by(models.DemandEntry.created_at.asc())
        .all()
    )
    return [
        schemas.DemandEntryAdminResponse(
            id=e.id,
            item_name=e.item_name,
            price=e.price,
            description=e.description,
            created_at=e.created_at,
            submitter_email=e.user.email if e.user else None,
        )
        for e in entries
    ]


@app.patch("/admin/demand/{entry_id}")
def admin_edit_demand_entry(
    entry_id: int,
    update: schemas.DemandEntryUpdate,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    entry = db.query(models.DemandEntry).filter(models.DemandEntry.id == entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    if update.item_name is not None:
        entry.item_name = update.item_name
    if update.price is not None:
        entry.price = update.price
    if update.description is not None:
        entry.description = update.description
    db.commit()
    cache.demand_invalidate()
    return {"message": "Entry updated"}


@app.delete("/admin/demand/{entry_id}")
def admin_delete_demand_entry(
    entry_id: int,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    entry = db.query(models.DemandEntry).filter(models.DemandEntry.id == entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    db.delete(entry)
    db.commit()
    cache.demand_invalidate()
    return {"message": "Entry deleted"}


@app.patch("/admin/demand/{entry_id}/status")
def admin_update_demand_status(
    entry_id: int,
    update: schemas.DemandStatusUpdate,
    db: Session = Depends(get_db),
    _: models.User = Depends(require_admin)
):
    entry = db.query(models.DemandEntry).filter(models.DemandEntry.id == entry_id).first()
    if not entry:
        raise HTTPException(status_code=404, detail="Entry not found")
    entry.status = update.status
    if update.status == "approved":
        entry.last_interacted_at = datetime.utcnow()
    db.commit()
    cache.demand_invalidate()
    return {"message": f"Entry {update.status}"}
