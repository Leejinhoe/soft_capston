import asyncio
from contextlib import suppress
import ast
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import smtplib
import ssl
import tempfile
import time
from urllib.parse import urlencode, urlsplit
from email.message import EmailMessage
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, Response
import httpx
import r2_storage
from social_auth import verify_social_token
from gridfs.errors import NoFile
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from account_moderation import (
    DELETED_NICKNAME,
    build_soft_delete_fields,
    serialize_report,
    serialize_warning,
)
from background_assets import select_background_asset
from story_background_pack import prefers_rear_journey
from character_assets import (
    VIDEO_ASSET_QUALITY_TIERS,
    build_character_action_hint,
    select_character_asset,
    select_character_motion_sheet,
    select_character_action_sheet,
    select_character_action_cycle_sheet,
    select_character_jump_cycle_sheet,
    select_character_run_cycle_sheet,
    select_character_target_journey_sheet,
)
from character_seed import DEFAULT_CHARACTERS, seed_default_character_profiles
from character_identity import (
    build_character_identity_context,
    identity_context_from_profile,
    with_character_identity,
)
from database import (
    character_profiles_collection,
    community_posts_collection,
    direct_messages_collection,
    email_verifications_collection,
    fit_vocabulary_collection,
    init_database,
    media_files_bucket,
    media_files_files_collection,
    media_jobs_collection,
    r2_media_index_collection,
    messages_collection,
    notices_collection,
    naver_oauth_states_collection,
    post_scraps_collection,
    password_resets_collection,
    reports_collection,
    stories_collection,
    temporary_emotion_analyses_collection,
    user_warnings_collection,
    users_collection,
    voice_samples_collection,
    visual_vocabulary_collection,
    vocabularies_collection,
)
from media_queue import (
    build_media_file_url,
    coerce_object_id,
    extract_media_result,
    serialize_datetime,
    serialize_media_job_document,
    serialize_object_id,
    serialize_optional_datetime,
)
from media_cache import build_media_cache_key
from media_revision import render_revision
from media_quality_gate import evaluate_media_quality
from story_video_assembly import assemble_scene_videos
from media_compositor import compose_background_scene, compose_story_scene
from hf_media_provider import (
    HfMediaError,
    build_video_motion_plan,
    generate_hf_fairytale_image,
    generate_hf_fairytale_video,
    get_hf_media_config,
)
from nvidia_media_provider import (
    flux_selected,
    flux3_selected,
    cosmos_selected,
    nvidia_media_selected,
    generate_flux_background,
    generate_flux3_scene,
    generate_cosmos_video,
    get_nvidia_media_config,
)
from models import (
    AccountWithdrawalSchema,
    AdminNoticeCreateSchema,
    AdminNoticeEmailSchema,
    AdminNoticeUpdateSchema,
    CharacterProfileUpsertSchema,
    CommunityCommentSchema,
    CommunityPostSchema,
    CommunityReportSchema,
    EmailVerificationSendSchema,
    EmailVerificationVerifySchema,
    LoginSchema,
    MediaGenerationSchema,
    MediaGenerationWithStorySchema,
    ReportResolutionSchema,
    SceneSchema,
    StoryCharacterChatSchema,
    StoryCharacterDiscoverySchema,
    StoryCharactersSchema,
    StoryReadingStateSchema,
    StoryPsychAnalysisSchema,
    TemporaryEmotionAnalysisSchema,
    TemporaryEmotionExplanationSchema,
    StorySchema,
    UserSchema,
    VocabularySchema,
    WarningCreateSchema,
    WarningResolutionSchema,
)
from story_cast import (
    build_story_cast,
    extract_character_name,
    normalize_persisted_story_cast,
    normalize_story_characters,
    select_scene_partner,
    select_story_cast_member,
)
from scene_contract import (
    apply_scene_contract,
    normalize_scene_contract,
    resolve_scene_contract,
    validate_scene_contract,
)
from visual_vocabulary_seed import load_visual_context, sync_visual_vocabulary
from story_emotion import analyze_choices
from colab_story_provider import (
    ColabStoryError as NvidiaLlmError,
    chat_with_character as nvidia_chat_with_character,
    discover_characters as nvidia_discover_characters,
    explain_story_choices as nvidia_explain_story_choices,
    explain_word as nvidia_explain_word,
    generate_story_continue as nvidia_generate_story_continue,
    generate_story_start as nvidia_generate_story_start,
    llm_readiness as nvidia_llm_readiness,
)

logger = logging.getLogger(__name__)


def configured_cors_origins() -> list[str]:
    raw = os.getenv("CORS_ALLOWED_ORIGINS", "")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def integrated_media_configuration() -> Dict[str, Any]:
    base_url = (
        os.getenv("AI_API_BASE_URL") or os.getenv("STORY_API_BASE_URL") or ""
    ).strip().rstrip("/")
    if not base_url:
        return {
            "mode": "integrated_server",
            "configured": False,
            "image_model": "@cf/black-forest-labs/flux-2-klein-4b",
            "configuration_error": (
                "DB 서버 환경에 AI_API_BASE_URL을 설정해야 합니다. "
                "Flutter의 .env 값은 DB 서버에 전달되지 않습니다."
            ),
        }

    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {
            "mode": "integrated_server",
            "configured": False,
            "image_model": "@cf/black-forest-labs/flux-2-klein-4b",
            "configuration_error": "AI_API_BASE_URL은 http(s) URL이어야 합니다.",
        }

    return {
        "mode": "integrated_server",
        "configured": True,
        "image_model": "@cf/black-forest-labs/flux-2-klein-4b",
        "configuration_error": None,
    }


def media_provider_readiness() -> Dict[str, Any]:
    nvidia_config = get_nvidia_media_config()
    if flux_selected():
        return nvidia_config
    if os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated":
        return integrated_media_configuration()

    provider = get_hf_media_config()
    configured = bool(provider.get("configured"))
    return {
        "mode": "backend_hf_provider",
        "configured": configured,
        "image_model": provider.get("image_model"),
        "configuration_error": None if configured else "HF_TOKEN이 설정되지 않았습니다.",
    }


async def checked_media_provider_readiness() -> Dict[str, Any]:
    status = media_provider_readiness()
    if status["mode"] == "nvidia_build_api":
        return status
    if status["mode"] != "integrated_server" or not status["configured"]:
        return status

    base_url = (
        (os.getenv("AI_API_BASE_URL") or os.getenv("STORY_API_BASE_URL") or "")
        .strip()
        .rstrip("/")
    )
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(3.0, connect=1.0),
            follow_redirects=False,
        ) as client:
            response = await client.get(f"{base_url}/health")
        try:
            health_payload = response.json()
        except ValueError:
            health_payload = {}
        healthy = (
            response.status_code == 200
            and isinstance(health_payload, dict)
            and health_payload.get("status") in {"ok", "ready"}
        )
        status["reachable"] = healthy
        if not healthy:
            status["connection_error"] = (
                f"통합 서버 상태 확인 실패 (HTTP {response.status_code})."
                if response.status_code != 200
                else "통합 서버 상태 응답을 확인하지 못했습니다."
            )
    except Exception as error:
        status["reachable"] = False
        status["connection_error"] = (
            "통합 서버에 연결할 수 없습니다. Colab 서버와 터널 주소를 확인하세요."
        )
        logger.warning(
            "Integrated media health check failed (host=%s, error=%s).",
            urlsplit(base_url).hostname or "unknown",
            type(error).__name__,
        )
    return status


async def checked_video_provider_readiness() -> Dict[str, Any]:
    if cosmos_selected():
        config = get_nvidia_media_config()
        return {
            "provider": config["video_provider"],
            "model": config["video_model"],
            "configured": config["api_key_configured"],
            "token_configured": config["api_key_configured"],
            "reachable": None,
            "connection_check": "verified_on_generation",
            "configuration_error": config["configuration_error"],
        }
    base_url = os.getenv("VIDEO_API_BASE_URL", "").strip().rstrip("/")
    token_configured = bool(os.getenv("VIDEO_API_TOKEN", "").strip())
    status: Dict[str, Any] = {
        "provider": "comfyui-t4",
        "model": "ltxv-2b-0.9.8-distilled-iq4_nl.gguf",
        "configured": bool(base_url and token_configured),
        "token_configured": token_configured,
        "reachable": False,
    }
    if not base_url or not token_configured:
        status["configuration_error"] = (
            "DB 서버 .env에 VIDEO_API_BASE_URL과 VIDEO_API_TOKEN을 설정해 주세요."
        )
        return status

    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        status["configured"] = False
        status["configuration_error"] = "VIDEO_API_BASE_URL은 http(s) URL이어야 합니다."
        return status

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(4.0, connect=2.0),
            follow_redirects=False,
        ) as client:
            response = await client.get(f"{base_url}/health")
        try:
            health_payload = response.json()
        except ValueError:
            health_payload = {}
        status["reachable"] = (
            response.status_code == 200
            and isinstance(health_payload, dict)
            and health_payload.get("status") == "ready"
        )
        if not status["reachable"]:
            status["connection_error"] = (
                f"영상 서버 상태 확인 실패 (HTTP {response.status_code})."
            )
    except Exception as error:
        status["connection_error"] = "영상 서버에 연결할 수 없습니다. Colab 주소와 세션을 확인해 주세요."
        logger.warning(
            "Video provider health check failed (host=%s, error=%s).",
            parsed.hostname or "unknown",
            type(error).__name__,
        )
    return status


def route_access_policy(path: str, method: str) -> str:
    normalized_method = method.upper()
    if normalized_method == "OPTIONS":
        return "public"
    if path.startswith("/api/admin/"):
        return "admin"
    if normalized_method == "PUT" and re.fullmatch(
        r"/api/media/characters/[a-zA-Z0-9_-]+", path
    ):
        return "admin"
    if path == "/api/users/me" or path.startswith("/api/users/me/"):
        return "authenticated"
    if re.fullmatch(r"/api/users/by-account/[^/]+", path):
        return "account_owner"
    if re.fullmatch(
        r"/api/users/[^/]+/(?:stories|vocabularies|emotion-summary|temporary-emotion-analyses(?:/[^/]+)?)",
        path,
    ):
        return "user_resource_owner"
    if re.fullmatch(r"/api/users/[^/]+(?:/(?:profile|password))?", path) and (
        normalized_method in {"DELETE", "PUT", "PATCH"}
    ):
        return "account_owner"
    if path.startswith("/api/media/"):
        return "authenticated"
    if path == "/api/auth/session" and normalized_method == "GET":
        return "authenticated"
    if path.startswith("/api/messages/") or path == "/api/messages":
        return "authenticated"
    if normalized_method == "GET" and re.fullmatch(
        r"/api/stories/[^/]+/(?:emotion-analysis|psych-analysis)", path
    ):
        return "authenticated"
    if path == "/api/vocabularies/add" and normalized_method == "POST":
        return "authenticated"
    if re.fullmatch(r"/api/vocabularies/[^/]+", path) and normalized_method == "DELETE":
        return "authenticated"
    if path.startswith("/api/community/") and normalized_method in {
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    }:
        return "authenticated"
    if path == "/api/community/reports" and normalized_method == "POST":
        return "authenticated"
    if path.startswith("/api/stories/") and normalized_method in {
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    }:
        return "authenticated"
    return "public"


def account_is_blocked(user: Dict[str, Any]) -> bool:
    blocked = {"deleted", "banned", "suspended"}
    return any(str(user.get(field) or "").strip().lower() in blocked
               for field in ("account_status", "status"))


async def session_user(auth: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    uid = str(auth.get("uid") or "")
    if not ObjectId.is_valid(uid):
        return None
    return await users_collection.find_one({"_id": ObjectId(uid)})

app = FastAPI(
    title="Fairytale Backend",
    description="FastAPI and MongoDB backend",
)

@app.middleware("http")
async def protect_sensitive_routes(request: Request, call_next):
    path = request.url.path
    method = request.method.upper()
    policy = route_access_policy(path, method)
    if policy == "public":
        authorization = request.headers.get("authorization")
        if authorization:
            try:
                auth = verify_access_token(authorization)
                user = await session_user(auth)
                if user and not account_is_blocked(user):
                    request.state.auth = auth
            except Exception:
                pass
        return await call_next(request)

    user_match = re.fullmatch(r"/api/users/([^/]+)(?:/(?:profile|password))?", path)
    account_lookup_match = re.fullmatch(r"/api/users/by-account/([^/]+)", path)
    user_resource_match = re.fullmatch(
        r"/api/users/([^/]+)/(?:stories|vocabularies|emotion-summary|temporary-emotion-analyses(?:/[^/]+)?)",
        path,
    )

    try:
        auth = verify_access_token(request.headers.get("authorization"))
    except Exception:
        return JSONResponse(
            status_code=401,
            content={"detail": "Authentication is required."},
        )

    user = await session_user(auth)
    if not user or account_is_blocked(user):
        return JSONResponse(status_code=401, content={"detail": "User session is no longer valid."})
    request.state.session_user = user

    if policy == "admin" and not is_admin_account_id(auth.get("account_id")):
        return JSONResponse(
            status_code=403,
            content={"detail": "Administrator permission is required."},
        )
    if policy == "account_owner" and (user_match or account_lookup_match):
        requested_account_id = (user_match or account_lookup_match).group(1)
        if auth.get("account_id") != requested_account_id:
            return JSONResponse(
                status_code=403,
                content={"detail": "You can only modify your own account."},
            )
    if policy == "user_resource_owner" and user_resource_match:
        requested_user_id = user_resource_match.group(1)
        if str(auth.get("uid") or "") != requested_user_id:
            return JSONResponse(
                status_code=403,
                content={"detail": "You can only access your own data."},
            )
    request.state.auth = auth
    return await call_next(request)


class UserUpdateSchema(BaseModel):
    nickname: Optional[str] = None
    email: Optional[str] = None
    email_verification_token: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    bio: Optional[str] = Field(default=None, max_length=300)


class DirectMessageCreateSchema(BaseModel):
    receiver_id: str = Field(min_length=1, max_length=128)
    content: str = Field(min_length=1, max_length=300)
    reply_to: Optional[str] = Field(default=None, max_length=64)


class NaverLoginSchema(BaseModel):
    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=1, max_length=256)


class SocialTokenSchema(BaseModel):
    token: str = Field(min_length=1, max_length=8192)
    token_type: Optional[str] = Field(default=None, max_length=20)


class VoiceSelectionSchema(BaseModel):
    id: str = Field(min_length=1, max_length=40)


class VoiceRenameSchema(BaseModel):
    name: str = Field(min_length=1, max_length=50)


class PasswordChangeSchema(BaseModel):
    current_password: str
    new_password: str


class PasswordResetRequestSchema(BaseModel):
    account_id: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=5, max_length=254)


class PasswordResetVerifySchema(PasswordResetRequestSchema):
    code: str = Field(min_length=6, max_length=6)


class PasswordResetConfirmSchema(BaseModel):
    reset_token: str = Field(min_length=20, max_length=200)
    new_password: str = Field(min_length=9, max_length=16)


class LikeSchema(BaseModel):
    account_id: Optional[str] = None


class OwnerActionSchema(BaseModel):
    account_id: Optional[str] = None
    user_id: Optional[str] = None
    delete_story: bool = False


class StoryUpdateSchema(BaseModel):
    user_id: Optional[str] = None
    title: Optional[str] = None


class AdminVisibilitySchema(BaseModel):
    account_id: str
    is_hidden: bool


class AdminUserStatusSchema(BaseModel):
    status: str
    reason: str = ""


GENRE_EMOJIS = {
    "?먰?吏": "?룿",
    "紐⑦뿕": "?뿺截?",
    "?곗젙": "?쩃",
    "?먯뿰": "?뙼",
    "?숇Ъ": "?맧",
    "誘몄뒪?곕━": "?뵇",
}

PASSWORD_ALGORITHM = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 120_000
ADMIN_ACCOUNT_ID = "1111"
AUTH_TOKEN_TTL_SECONDS = 24 * 60 * 60
_auth_secret_source = (
    os.getenv("APP_AUTH_SECRET")
    or os.getenv("JWT_SECRET_KEY")
    or secrets.token_urlsafe(48)
)
AUTH_TOKEN_SECRET = hashlib.sha256(
    f"fairytale-auth-v1|{_auth_secret_source}".encode("utf-8")
).digest()
MEDIA_JOB_SYNC_INTERVAL_SECONDS = 5
MEDIA_GENERATION_WORKER_INTERVAL_SECONDS = 2
MEDIA_JOB_STALE_SECONDS = 15 * 60
MEDIA_JOB_HEARTBEAT_SECONDS = max(
    10,
    int(os.getenv("MEDIA_JOB_HEARTBEAT_SECONDS", "30")),
)
MEDIA_MAX_ACTIVE_JOBS_PER_USER = max(
    1,
    int(os.getenv("MEDIA_MAX_ACTIVE_JOBS_PER_USER", "12")),
)
MEDIA_GENERATION_WORKER_ID = f"fastapi-{secrets.token_hex(4)}"
JOURNEY_VIDEO_WORKER_INTERVAL_SECONDS = 2
JOURNEY_VIDEO_STALE_SECONDS = 20 * 60
JOURNEY_VIDEO_MAX_ATTEMPTS = 3
JOURNEY_VIDEO_MAX_IMAGE_BYTES = 10_000_000
JOURNEY_VIDEO_MAX_TOTAL_IMAGE_BYTES = 150_000_000
JOURNEY_VIDEO_MAX_OUTPUT_BYTES = 30_000_000
media_job_sync_task: Optional[asyncio.Task] = None
media_generation_worker_task: Optional[asyncio.Task] = None
journey_video_worker_task: Optional[asyncio.Task] = None
media_enqueue_locks: Dict[str, asyncio.Lock] = {}
notice_email_tasks: set[asyncio.Task] = set()


def is_admin_account_id(account_id: Optional[str]) -> bool:
    return str(account_id or "").strip() == ADMIN_ACCOUNT_ID


EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
EMAIL_VERIFICATION_TTL_MINUTES = max(
    3,
    int(os.getenv("EMAIL_VERIFICATION_TTL_MINUTES", "10")),
)
EMAIL_VERIFICATION_EXPOSE_CODE = (
    os.getenv("EMAIL_VERIFICATION_EXPOSE_CODE", "false").strip().lower()
    in {"1", "true", "yes", "on"}
)


def normalize_email(value: Optional[str]) -> Optional[str]:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    if len(normalized) > 254 or not EMAIL_PATTERN.fullmatch(normalized):
        raise HTTPException(status_code=400, detail="올바른 이메일 주소를 입력해 주세요.")
    return normalized


def safe_normalize_email(value: Optional[str]) -> Optional[str]:
    try:
        return normalize_email(value)
    except HTTPException:
        logger.warning("Ignoring malformed stored email address: %r", value)
        return None


def _secret_digest(value: str) -> str:
    return hmac.new(
        AUTH_TOKEN_SECRET,
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _smtp_settings() -> Dict[str, Any]:
    host = os.getenv("SMTP_HOST", "").strip()
    username = (os.getenv("SMTP_USERNAME") or os.getenv("SMTP_USER") or "").strip()
    sender = (
        os.getenv("SMTP_FROM_EMAIL")
        or os.getenv("SMTP_FROM")
        or username
        or ""
    ).strip()
    password = os.getenv("SMTP_PASSWORD", "")
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    truthy = {"1", "true", "yes", "on"}
    ssl_value = os.getenv("SMTP_USE_SSL")
    starttls_value = os.getenv("SMTP_USE_STARTTLS")
    use_ssl = port == 465 if ssl_value is None else ssl_value.strip().lower() in truthy
    use_starttls = (
        not use_ssl and port != 25
        if starttls_value is None
        else starttls_value.strip().lower() in truthy
    )
    return {
        "host": host,
        "port": port,
        "sender": sender,
        "username": username,
        "password": password,
        "use_ssl": use_ssl,
        "use_starttls": use_starttls,
    }


def smtp_is_configured() -> bool:
    settings = _smtp_settings()
    return bool(settings["host"] and settings["sender"])


def send_smtp_message(
    *, recipient: str, subject: str, body: str, html_body: Optional[str] = None
) -> None:
    settings = _smtp_settings()
    if not settings["host"] or not settings["sender"]:
        raise RuntimeError("SMTP_HOST와 SMTP_FROM_EMAIL (또는 SMTP_FROM) 설정이 필요합니다.")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings["sender"]
    message["To"] = recipient
    message.set_content(body)
    if html_body:
        message.add_alternative(html_body, subtype="html")

    if settings["use_ssl"]:
        with smtplib.SMTP_SSL(
            settings["host"],
            settings["port"],
            timeout=20,
            context=ssl.create_default_context(),
        ) as server:
            if settings["username"] and settings["password"]:
                server.login(settings["username"], settings["password"])
            server.send_message(message)
        return

    with smtplib.SMTP(settings["host"], settings["port"], timeout=20) as server:
        if settings["use_starttls"]:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        if settings["username"] and settings["password"]:
            server.login(settings["username"], settings["password"])
        server.send_message(message)


def render_email_verification_html(code: str, ttl_minutes: int) -> str:
    safe_code = html.escape(code)
    return f"""<!doctype html>
<html lang="ko">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f1fb;font-family:Arial,'Malgun Gothic',sans-serif;color:#26133d;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f1fb;padding:32px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#fff;border-radius:20px;overflow:hidden;">
        <tr><td style="padding:24px 28px;background:#8b5cf6;background-image:linear-gradient(135deg,#8b5cf6,#ec4899);color:#fff;">
          <div style="font-size:22px;font-weight:700;">📖 AI Fairy Tale</div>
          <div style="margin-top:5px;font-size:13px;color:#f3e8ff;">AI와 함께 만드는 나만의 동화</div>
        </td></tr>
        <tr><td style="padding:30px 28px;">
          <h1 style="margin:0 0 12px;font-size:21px;">이메일 주소를 확인해 주세요</h1>
          <p style="margin:0;font-size:15px;line-height:1.7;color:#514663;">회원가입을 완료하려면 아래 인증번호를 입력해 주세요.</p>
          <div style="margin:24px 0;padding:20px 12px;text-align:center;background:#f7f2ff;border:1px solid #e9ddff;border-radius:14px;">
            <span style="font-size:32px;font-weight:700;letter-spacing:9px;color:#6d28d9;">{safe_code}</span>
          </div>
          <p style="margin:0;font-size:14px;line-height:1.7;color:#6b6178;">인증번호는 발송 시점부터 {ttl_minutes}분 동안 유효합니다. 본인이 요청하지 않았다면 이 메일을 무시하셔도 됩니다.</p>
        </td></tr>
        <tr><td style="padding:18px 28px;background:#faf8ff;border-top:1px solid #ede9fe;font-size:12px;line-height:1.6;color:#8a7fa8;">이 메일은 동화 AI 회원가입 인증을 위해 발송되었습니다.</td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def render_notice_email_html(title: str, content: str) -> str:
    safe_title = html.escape(title)
    safe_content = html.escape(content.replace('\r\n', '\n').replace('\r', '\n')).replace('\n', '<br>\n')
    return f"""<!doctype html>
<html lang="ko">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f1fb;font-family:Arial,'Malgun Gothic',sans-serif;color:#26133d;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f1fb;padding:32px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;background:#fff;border-radius:20px;overflow:hidden;">
        <tr><td style="padding:24px 28px;background:#8b5cf6;background-image:linear-gradient(135deg,#8b5cf6,#ec4899);color:#fff;">
          <div style="font-size:22px;font-weight:700;">📖 AI Fairy Tale</div>
          <div style="margin-top:5px;font-size:13px;color:#f3e8ff;">AI와 함께 만드는 나만의 동화</div>
        </td></tr>
        <tr><td style="padding:30px 28px;">
          <div style="margin-bottom:12px;font-size:13px;font-weight:700;color:#7c3aed;">공지사항</div>
          <h1 style="margin:0 0 20px;font-size:21px;line-height:1.5;overflow-wrap:anywhere;word-break:break-word;">{safe_title}</h1>
          <div style="padding:20px;background:#f7f2ff;border:1px solid #e9ddff;border-radius:14px;font-size:15px;line-height:1.8;color:#514663;overflow-wrap:anywhere;word-break:break-word;">{safe_content}</div>
          <p style="margin:22px 0 0;font-size:14px;line-height:1.7;color:#6b6178;">항상 AI Fairy Tale과 함께해 주셔서 감사합니다.</p>
        </td></tr>
        <tr><td style="padding:18px 28px;background:#faf8ff;border-top:1px solid #ede9fe;font-size:12px;line-height:1.6;color:#8a7fa8;">이 메일은 AI Fairy Tale 공지사항을 안내하기 위해 발송되었습니다.</td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


async def consume_email_verification_token(email: str, token: Optional[str]) -> None:
    if not token:
        raise HTTPException(
            status_code=400,
            detail="이메일 인증을 완료한 뒤 다시 시도해 주세요.",
        )
    now = datetime.utcnow()
    record = await email_verifications_collection.find_one(
        {
            "email": email,
            "verification_token_hash": _secret_digest(token.strip()),
            "verified_at": {"$ne": None},
            "verification_expires_at": {"$gt": now},
        }
    )
    if not record:
        raise HTTPException(
            status_code=400,
            detail="이메일 인증이 만료되었거나 유효하지 않습니다.",
        )
    await email_verifications_collection.delete_one({"_id": record["_id"]})


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PASSWORD_ITERATIONS,
    ).hex()
    return f"{PASSWORD_ALGORITHM}${PASSWORD_ITERATIONS}${salt}${digest}"


def verify_password(password: str, saved_password: str) -> bool:
    if saved_password.startswith(f"{PASSWORD_ALGORITHM}$"):
        try:
            _, iterations, salt, digest = saved_password.split("$", 3)
            candidate = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                int(iterations),
            ).hex()
            return hmac.compare_digest(candidate, digest)
        except (ValueError, TypeError):
            return False

    # 湲곗〈 DB???됰Ц?쇰줈 ?ㅼ뼱媛?鍮꾨?踰덊샇??濡쒓렇?몄? ?덉슜?섍퀬, ?깃났 ???댁떆濡??낃렇?덉씠?쒗븳??
    return hmac.compare_digest(saved_password, password)


def issue_access_token(user: Dict[str, Any]) -> str:
    payload = {
        "uid": str(user["_id"]),
        "account_id": str(user.get("account_id") or ""),
        "exp": int(time.time()) + AUTH_TOKEN_TTL_SECONDS,
    }
    payload_bytes = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=")
    signature = hmac.new(AUTH_TOKEN_SECRET, encoded, hashlib.sha256).digest()
    return (
        f"{encoded.decode('ascii')}."
        f"{base64.urlsafe_b64encode(signature).rstrip(b'=').decode('ascii')}"
    )


def verify_access_token(authorization: Optional[str]) -> Dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ValueError("Missing bearer token.")
    token = authorization.split(" ", 1)[1].strip()
    encoded, encoded_signature = token.split(".", 1)
    expected = hmac.new(
        AUTH_TOKEN_SECRET,
        encoded.encode("ascii"),
        hashlib.sha256,
    ).digest()
    signature = base64.urlsafe_b64decode(
        encoded_signature + "=" * (-len(encoded_signature) % 4)
    )
    if not hmac.compare_digest(expected, signature):
        raise ValueError("Invalid token signature.")
    payload_bytes = base64.urlsafe_b64decode(
        encoded + "=" * (-len(encoded) % 4)
    )
    payload = json.loads(payload_bytes.decode("utf-8"))
    if int(payload.get("exp") or 0) <= int(time.time()):
        raise ValueError("Expired token.")
    if not payload.get("uid") or not payload.get("account_id"):
        raise ValueError("Incomplete token.")
    return payload


def owner_matches(document_user_id, requested_user_id: Optional[str]) -> bool:
    if not requested_user_id:
        return True
    return str(document_user_id) == str(requested_user_id)


def authenticated_user_id(request: Request) -> str:
    auth = getattr(request.state, "auth", None) or {}
    user_id = str(auth.get("uid") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="Authentication is required.")
    return user_id


def authenticated_account_id(request: Request) -> str:
    auth = getattr(request.state, "auth", None) or {}
    account_id = str(auth.get("account_id") or "").strip()
    if not account_id:
        raise HTTPException(status_code=401, detail="Authentication is required.")
    return account_id


async def authenticated_user_profile(request: Request) -> Dict[str, Any]:
    user_id = authenticated_user_id(request)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=401, detail="Invalid authenticated user.")
    user = getattr(request.state, "session_user", None) or await users_collection.find_one({"_id": ObjectId(user_id)})
    if not user or account_is_blocked(user):
        raise HTTPException(status_code=401, detail="User session is no longer valid.")
    return user


@app.get("/api/users/me/voice-sample")
async def get_voice_sample(request: Request):
    user = await authenticated_user_profile(request)
    sample = user.get("voice_sample")
    if not sample:
        raise HTTPException(status_code=404, detail="저장된 목소리가 없어요.")
    return Response(content=bytes(sample), media_type="audio/wav",
                    headers={"Cache-Control": "private, no-store"})


@app.put("/api/users/me/voice-sample")
async def put_voice_sample(request: Request):
    user = await authenticated_user_profile(request)
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 1_000_000:
            raise HTTPException(status_code=413, detail="녹음 파일이 너무 커요.")
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise HTTPException(status_code=400, detail="올바른 WAV 녹음이 아니에요.")
    result = await users_collection.update_one(
        {"_id": user["_id"], "account_status": {"$ne": "deleted"}},
        {"$set": {"voice_sample": bytes(data)}},
    )
    if not result.matched_count:
        raise HTTPException(status_code=401, detail="User session is no longer valid.")
    return {"saved": True}


@app.delete("/api/users/me/voice-sample")
async def delete_voice_sample(request: Request):
    user = await authenticated_user_profile(request)
    await users_collection.update_one({"_id": user["_id"]}, {"$unset": {"voice_sample": "", "voice_sample_name": ""}})
    return {"deleted": True}


async def owned_voice_sample(sample_id: str, user: dict):
    if not ObjectId.is_valid(sample_id):
        raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    sample = await voice_samples_collection.find_one({"_id": ObjectId(sample_id), "owner_id": user["_id"]})
    if not sample:
        raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    return sample


@app.get("/api/users/me/voice-samples")
async def list_voice_samples(request: Request):
    user = await authenticated_user_profile(request)
    items = [{"id": "legacy", "name": user.get("voice_sample_name") or "기존 녹음"}] if user.get("voice_sample") else []
    async for sample in voice_samples_collection.find({"owner_id": user["_id"]}, {"name": 1}).sort("created_at", -1):
        items.append({"id": str(sample["_id"]), "name": sample.get("name", "녹음")})
    selected = user.get("selected_voice_sample_id") or ("legacy" if user.get("voice_sample") else "default")
    if selected != "default" and not any(item["id"] == selected for item in items):
        selected = "default"
    return {"items": items, "selected_id": selected}


@app.post("/api/users/me/voice-samples")
async def add_voice_sample(request: Request, audio: UploadFile = File(...), name: str = Query(..., min_length=1, max_length=50)):
    user = await authenticated_user_profile(request)
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="목소리 이름을 입력해 주세요.")
    data = await audio.read(1_000_001)
    if len(data) > 1_000_000:
        raise HTTPException(status_code=413, detail="녹음 파일이 너무 커요.")
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise HTTPException(status_code=400, detail="올바른 WAV 녹음이 아니에요.")
    result = await voice_samples_collection.insert_one({"owner_id": user["_id"], "name": name,
                                                        "audio": data, "created_at": datetime.utcnow()})
    return {"id": str(result.inserted_id), "name": name}


@app.get("/api/users/me/voice-samples/{sample_id}/audio")
async def get_voice_sample_by_id(sample_id: str, request: Request):
    user = await authenticated_user_profile(request)
    data = user.get("voice_sample") if sample_id == "legacy" else (await owned_voice_sample(sample_id, user)).get("audio")
    if not data:
        raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    return Response(content=bytes(data), media_type="audio/wav", headers={"Cache-Control": "private, no-store"})


@app.patch("/api/users/me/voice-samples/{sample_id}")
async def rename_voice_sample(sample_id: str, payload: VoiceRenameSchema, request: Request):
    user = await authenticated_user_profile(request)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="목소리 이름을 입력해 주세요.")
    if sample_id == "legacy":
        if not user.get("voice_sample"):
            raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
        await users_collection.update_one({"_id": user["_id"]}, {"$set": {"voice_sample_name": name}})
    else:
        await owned_voice_sample(sample_id, user)
        result = await voice_samples_collection.update_one(
            {"_id": ObjectId(sample_id), "owner_id": user["_id"]}, {"$set": {"name": name}}
        )
        if not result.matched_count:
            raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    return {"id": sample_id, "name": name}


@app.put("/api/users/me/voice-samples/{sample_id}/audio")
async def replace_voice_sample_audio(sample_id: str, request: Request):
    user = await authenticated_user_profile(request)
    if sample_id == "legacy":
        if not user.get("voice_sample"):
            raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    else:
        await owned_voice_sample(sample_id, user)
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > 1_000_000:
            raise HTTPException(status_code=413, detail="녹음 파일이 너무 커요.")
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise HTTPException(status_code=400, detail="올바른 WAV 녹음이 아니에요.")
    if sample_id == "legacy":
        result = await users_collection.update_one({"_id": user["_id"]}, {"$set": {"voice_sample": bytes(data)}})
    else:
        result = await voice_samples_collection.update_one(
            {"_id": ObjectId(sample_id), "owner_id": user["_id"]}, {"$set": {"audio": bytes(data)}}
        )
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    return {"saved": True}


@app.put("/api/users/me/voice-samples/selection")
async def select_voice_sample(payload: VoiceSelectionSchema, request: Request):
    user = await authenticated_user_profile(request)
    if payload.id == "legacy":
        if not user.get("voice_sample"):
            raise HTTPException(status_code=404, detail="목소리를 찾을 수 없어요.")
    elif payload.id != "default":
        await owned_voice_sample(payload.id, user)
    await users_collection.update_one({"_id": user["_id"]}, {"$set": {"selected_voice_sample_id": payload.id}})
    return {"selected_id": payload.id}


@app.delete("/api/users/me/voice-samples/{sample_id}")
async def delete_voice_sample_by_id(sample_id: str, request: Request):
    user = await authenticated_user_profile(request)
    if sample_id == "legacy":
        await users_collection.update_one({"_id": user["_id"]}, {"$unset": {"voice_sample": "", "voice_sample_name": ""}})
    else:
        await owned_voice_sample(sample_id, user)
        await voice_samples_collection.delete_one({"_id": ObjectId(sample_id), "owner_id": user["_id"]})
    await users_collection.update_one({"_id": user["_id"], "selected_voice_sample_id": sample_id},
                                      {"$set": {"selected_voice_sample_id": "default"}})
    return {"deleted": True}


def is_shared_character_asset(metadata: Dict[str, Any]) -> bool:
    asset_role = str(metadata.get("asset_role") or "").strip().lower()
    character_key = str(metadata.get("character_key") or "").strip()
    return asset_role.startswith("character_") and bool(character_key)


def story_owner_ids(user: Dict[str, Any]) -> list:
    """Include the public IDs used by the older app-integration server."""
    values = [str(user["_id"]), user["_id"]]
    for field in ("id", "social_id", "kakao_id"):
        value = str(user.get(field) or "").strip()
        if value and value not in values:
            values.append(value)
    return values


async def require_story_owner(story_id: str, request: Request) -> Dict[str, Any]:
    story_object_id = require_object_id(story_id, "story_id")
    story = await stories_collection.find_one({"_id": story_object_id})
    if not story:
        raise HTTPException(status_code=404, detail="Story not found.")
    if not owner_matches(story.get("user_id"), authenticated_user_id(request)):
        user = await authenticated_user_profile(request)
        if str(story.get("user_id")) not in {str(value) for value in story_owner_ids(user)}:
            raise HTTPException(status_code=403, detail="Only the story owner can modify it.")
    return story


async def require_media_job_owner(job: Dict[str, Any], request: Request) -> None:
    user_id = authenticated_user_id(request)
    owner_user_id = str(job.get("owner_user_id") or "").strip()
    if owner_user_id:
        if not owner_matches(owner_user_id, user_id):
            raise HTTPException(status_code=403, detail="Media job access denied.")
        return

    story_id = serialize_object_id(job.get("story_id"))
    if story_id:
        await require_story_owner(story_id, request)
        return

    auth = getattr(request.state, "auth", None) or {}
    if not is_admin_account_id(auth.get("account_id")):
        raise HTTPException(status_code=403, detail="Legacy media job access denied.")


def user_id_filter(user_id: str):
    values = [user_id]
    if ObjectId.is_valid(user_id):
        values.append(ObjectId(user_id))
    return {"$in": values}


def story_id_filter(story_ids: list):
    values = [str(story_id) for story_id in story_ids]
    values.extend(story_ids)
    return {"$in": values}


def require_object_id(value: str, field_name: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}.")
    return ObjectId(value)


def normalize_media_story_target(
    story_id: Optional[str],
    step_number: Optional[int],
    *,
    require_positive_step: bool = False,
):
    normalized_story_id = story_id.strip() if isinstance(story_id, str) else story_id
    if normalized_story_id == "":
        normalized_story_id = None

    has_story_id = normalized_story_id is not None
    has_step_number = step_number is not None
    if has_story_id != has_step_number:
        raise HTTPException(
            status_code=400,
            detail="story_id and step_number must be provided together.",
        )

    if not has_story_id:
        return None, None

    if not ObjectId.is_valid(normalized_story_id):
        raise HTTPException(status_code=400, detail="Invalid story_id.")

    if require_positive_step and step_number <= 0:
        raise HTTPException(
            status_code=400,
            detail="step_number must be greater than 0 for media jobs.",
        )

    return normalized_story_id, step_number


def normalize_character_key(character_key: str) -> str:
    normalized = character_key.strip().lower()
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789_-")
    if (
        not normalized
        or len(normalized) > 64
        or normalized[0] not in set("abcdefghijklmnopqrstuvwxyz0123456789")
        or any(character not in allowed for character in normalized)
    ):
        raise HTTPException(
            status_code=400,
            detail="character_key must use lowercase letters, numbers, hyphens, or underscores.",
        )
    return normalized


def normalize_story_character_overrides(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}

    normalized: Dict[str, str] = {}
    for raw_role, raw_character_key in value.items():
        role = str(raw_role).strip().lower()
        character_key = str(raw_character_key).strip()
        if not role or not character_key:
            continue
        normalized[role[:40]] = normalize_character_key(character_key)
    return normalized


def serialize_character_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": serialize_object_id(profile.get("_id")),
        "character_key": profile.get("character_key"),
        "name": profile.get("name"),
        "gender": profile.get("gender"),
        "age_group": profile.get("age_group"),
        "role_tags": profile.get("role_tags", []),
        "description": profile.get("description"),
        "style_prompt": profile.get("style_prompt"),
        "genres": profile.get("genres", []),
        "assets": profile.get("assets", []),
        "active": bool(profile.get("active", True)),
        "created_at": serialize_optional_datetime(profile.get("created_at")),
        "updated_at": serialize_optional_datetime(profile.get("updated_at")),
    }


async def load_active_character_profile(
    character_key: Optional[str],
    genre: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if character_key:
        normalized = normalize_character_key(character_key)
        return await character_profiles_collection.find_one(
            {"character_key": normalized, "active": True}
        )
    if genre and genre.strip():
        return await character_profiles_collection.find_one(
            {"genres": genre.strip().lower(), "active": True},
            sort=[("updated_at", -1)],
        )
    return None


async def load_semantic_partner_profile(
    primary_character_key: Optional[str],
    genre: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    query: Dict[str, Any] = {
        "active": True,
        "assets.0": {"$exists": True},
    }
    normalized_primary = str(primary_character_key or "").strip().lower()
    if normalized_primary:
        query["character_key"] = {"$ne": normalized_primary}

    if genre and genre.strip():
        genre_match = await character_profiles_collection.find_one(
            {**query, "genres": genre.strip().lower()},
            sort=[("updated_at", -1), ("character_key", 1)],
        )
        if genre_match:
            return genre_match
    return await character_profiles_collection.find_one(
        query,
        sort=[("updated_at", -1), ("character_key", 1)],
    )


async def ensure_active_character_profile(character_key: Optional[str]) -> None:
    if os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated":
        return
    if character_key and not await load_active_character_profile(character_key):
        raise HTTPException(status_code=404, detail="Active character profile not found.")


async def ensure_story_character_profile(
    story_id: Optional[str],
    character_key: Optional[str],
) -> None:
    if not story_id:
        return
    story_cast = await load_story_cast(story_id)
    if not character_key or not str(character_key).strip():
        raise HTTPException(
            status_code=409,
            detail="Story media requests must include the story's locked character_key.",
        )
    normalized_key = str(character_key).strip().lower()
    allowed_keys = {
        str(member.get("character_key") or "").strip().lower()
        for member in story_cast
        if isinstance(member, dict)
    }
    if normalized_key not in allowed_keys:
        logger.warning(
            "Story media cast mismatch: story_id=%s requested=%s allowed=%s",
            story_id, normalized_key, sorted(allowed_keys),
        )
        raise HTTPException(
            status_code=409,
            detail="Selected character does not belong to this story cast.",
        )


async def build_persistent_story_cast(
    characters: Dict[str, str],
    genre: Optional[str],
    character_overrides: Optional[Dict[str, str]] = None,
) -> list:
    normalized = normalize_story_characters(characters)
    if not normalized:
        return []
    overrides = normalize_story_character_overrides(character_overrides)
    profiles = await character_profiles_collection.find(
        {"active": True, "assets.0": {"$exists": True}}
    ).to_list(length=100)
    available_keys = {
        str(profile.get("character_key") or "").strip().lower()
        for profile in profiles
    }
    unavailable = sorted(set(overrides.values()).difference(available_keys))
    if unavailable:
        raise HTTPException(
            status_code=409,
            detail="Selected character profile is not available.",
        )
    return build_story_cast(
        normalized,
        profiles,
        genre=genre,
        character_overrides=overrides,
    )


async def load_story_cast_member(
    story_id: Optional[str],
    story_text: str,
) -> Optional[Dict[str, Any]]:
    story_cast = await load_story_cast(story_id)
    return select_story_cast_member(story_cast, story_text)


async def load_story_cast(story_id: Optional[str]) -> list:
    if not story_id or not ObjectId.is_valid(story_id):
        return []
    story = await stories_collection.find_one(
        {"_id": ObjectId(story_id)},
        {
            "story_cast": 1,
            "characters": 1,
            "character_overrides": 1,
            "genre": 1,
        },
    )
    if not story:
        return []
    characters = normalize_story_characters((story or {}).get("characters"))
    overrides = normalize_story_character_overrides(
        (story or {}).get("character_overrides")
    )
    story_cast = (story or {}).get("story_cast")
    if isinstance(story_cast, list) and story_cast:
        repaired_cast = normalize_persisted_story_cast(story_cast, characters)
        hero = next((member for member in repaired_cast if member.get("role") == "hero"), None)
        selected_key = overrides.get("hero")
        if hero and selected_key and hero.get("character_key") != selected_key:
            # Repair from the saved user selection, never from an arbitrary media request.
            selected_cast = await build_persistent_story_cast(
                {"hero": hero.get("source_description") or hero.get("name") or "주인공"},
                story.get("genre"),
                {"hero": selected_key},
            )
            replacement = {**selected_cast[0], "name": hero.get("name")}
            repaired_cast = [replacement if member is hero else member for member in repaired_cast]
        if repaired_cast != story_cast:
            await stories_collection.update_one(
                {"_id": ObjectId(story_id)},
                {"$set": {"story_cast": repaired_cast, "character_identity_locked": True}},
            )
            logger.info("Repaired stored story character identities: story_id=%s", story_id)
        return repaired_cast

    if not characters and overrides:
        characters = {
            role: "The selected story character"
            for role in overrides
            if role != "key_item"
        }
    if not characters:
        characters = {"hero": "Legacy story hero"}

    migrated_cast = await build_persistent_story_cast(
        characters,
        (story or {}).get("genre"),
        overrides,
    )
    if migrated_cast:
        await stories_collection.update_one(
            {"_id": ObjectId(story_id)},
            {
                "$set": {
                    "story_cast": migrated_cast,
                    "characters": characters,
                    "character_identity_locked": True,
                    "schema_version": 2,
                    "updated_at": datetime.utcnow(),
                }
            },
        )
    return migrated_cast


async def ensure_story_scene_exists(story_id: str, step_number: int):
    story = await stories_collection.find_one(
        {"_id": ObjectId(story_id), "scenes.step_number": step_number},
        {"_id": 1},
    )
    if not story:
        raise HTTPException(status_code=404, detail="Scene not found for this story.")


def _media_job_request_value(job: Dict[str, Any], key: str, default: Any = None) -> Any:
    request_payload = job.get("request") if isinstance(job.get("request"), dict) else {}
    return job.get(key) if job.get(key) is not None else request_payload.get(key, default)


def _media_file_extension(content_type: Optional[str]) -> str:
    normalized = (content_type or "").split(";")[0].strip().lower()
    if normalized == "image/jpeg":
        return "jpg"
    if normalized == "image/webp":
        return "webp"
    if normalized == "image/gif":
        return "gif"
    if normalized == "video/mp4":
        return "mp4"
    if normalized == "video/webm":
        return "webm"
    return "png"


async def upload_generated_media_file(
    *,
    content: bytes,
    content_type: str,
    media_kind: str,
    job_id: Optional[str] = None,
    story_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    step_number: Optional[int] = None,
    provider: str = "huggingface",
    model: Optional[str] = None,
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    extension = _media_file_extension(content_type)
    token = job_id or secrets.token_hex(12)
    filename = f"{media_kind}_{token}.{extension}"
    metadata = {
        "content_type": content_type,
        "media_kind": media_kind,
        "provider": provider,
        "model": model,
        "job_id": job_id,
        "story_id": story_id,
        "owner_user_id": owner_user_id,
        "step_number": step_number,
        "created_at": datetime.utcnow().isoformat(),
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    if r2_storage.enabled() and media_kind in {"image", "video"}:
        if len(content) > 128 * 1024 * 1024:
            raise ValueError("Generated media exceeds the 128 MiB R2 limit.")
        file_id = ObjectId()
        key = r2_storage.object_key(story_id, media_kind, str(file_id))
        digest = await r2_storage.put(key, content, content_type)
        try:
            await r2_media_index_collection.insert_one({
                "_id": file_id,
                "key": key,
                "sha256": digest,
                "size": len(content),
                "metadata": metadata,
            })
        except Exception:
            try:
                await r2_storage.delete(key)
            except Exception:
                logger.exception("Failed to clean up an unindexed R2 object")
            raise
        file_id_text = str(file_id)
        return {"file_id": file_id_text,
                "url": build_media_file_url(file_id_text, media_kind)}
    file_id = await media_files_bucket.upload_from_stream(
        filename,
        content,
        metadata=metadata,
    )
    file_id_text = serialize_object_id(file_id)
    return {
        "file_id": file_id_text,
        "url": build_media_file_url(file_id_text, media_kind),
    }


def inspect_generated_media(
    content: bytes,
    *,
    content_type: str,
    metadata: Optional[Dict[str, Any]] = None,
    expected_character_key: Optional[str] = None,
    expected_asset_fingerprint: Optional[str] = None,
    thresholds: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run the model-free quality gate on generated bytes before GridFS upload."""

    media_kind = "video" if content_type.lower().startswith("video/") else "image"
    suffix = ".mp4" if media_kind == "video" else ".png"
    temporary_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
            handle.write(content or b"")
            temporary_path = Path(handle.name)
        return evaluate_media_quality(
            temporary_path,
            media_kind,
            metadata=metadata,
            expected_character_key=expected_character_key,
            expected_asset_fingerprint=expected_asset_fingerprint,
            thresholds=thresholds,
        )
    finally:
        if temporary_path is not None:
            with suppress(FileNotFoundError):
                temporary_path.unlink()


def bind_scene_contract_participants(
    contract: Dict[str, Any],
    *,
    primary_member: Optional[Dict[str, Any]],
    secondary_member: Optional[Dict[str, Any]],
    story_cast: list,
    environment_only: bool,
) -> Dict[str, Any]:
    """Bind a scene contract to persisted cast keys before media generation."""

    bound = dict(contract)
    declared = [
        dict(item)
        for item in (bound.get("participants") or [])
        if isinstance(item, dict) and item.get("character_key")
    ]
    allowed_keys = {
        str(member.get("character_key") or "").strip().lower()
        for member in story_cast
        if isinstance(member, dict) and member.get("character_key")
    }
    for member in (primary_member, secondary_member):
        if isinstance(member, dict) and member.get("character_key"):
            allowed_keys.add(str(member["character_key"]).strip().lower())

    if declared:
        declared_keys = {
            str(item.get("character_key") or "").strip().lower()
            for item in declared
        }
        if any(key not in allowed_keys for key in declared_keys):
            bound["validation_errors"] = ["participant_not_in_story_cast"]
            bound["valid"] = False
            return bound
        participants = declared
    elif environment_only:
        participants = []
    else:
        participants = []
        for member in (primary_member, secondary_member):
            if isinstance(member, dict) and member.get("character_key"):
                participants.append(
                    {
                        "character_key": str(member["character_key"]).strip(),
                        "role": member.get("role"),
                    }
                )

    bound["participants"] = participants
    bound["character_keys"] = [item["character_key"] for item in participants]
    bound["participant_roles"] = {
        item["character_key"]: item.get("role")
        for item in participants
        if item.get("character_key") and item.get("role")
    }
    bound["participant_count"] = len(participants)
    bound["validation_errors"] = validate_scene_contract(bound)
    bound["valid"] = not bound["validation_errors"]
    return bound


def use_solo_scene_when_partner_unavailable(
    contract: Dict[str, Any], motion_plan: Dict[str, Any]
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Relax only missing-partner visual constraints, preserving cast validation."""
    errors = set(contract.get("validation_errors") or [])
    if not errors or not errors.issubset({"partner_required", "action_requires_partner"}):
        return contract, motion_plan
    solo = dict(contract)
    solo["original_action"] = solo.get("action")
    solo["action"] = "stand"
    solo["requires_partner"] = False
    solo["validation_errors"] = []
    solo["validation_errors"] = validate_scene_contract(solo)
    solo["valid"] = not solo["validation_errors"]
    plan = dict(motion_plan)
    plan.update({"action": "stand", "requires_partner": False})
    return solo, plan


async def download_gridfs_file(file_id: str) -> bytes:
    object_id = coerce_object_id(file_id)
    if object_id is None:
        raise ValueError(f"Invalid GridFS file id: {file_id}")
    grid_out = await media_files_bucket.open_download_stream(object_id)
    chunks = []
    try:
        while True:
            chunk = await grid_out.readchunk()
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        close = getattr(grid_out, "close", None)
        if callable(close):
            close()
    return b"".join(chunks)


async def download_character_reference_asset(
    profile: Dict[str, Any],
    selected_asset: Dict[str, Any],
) -> tuple[Dict[str, Any], bytes]:
    """Use the preferred pose when readable, otherwise another image of this character."""
    assets = profile.get("assets") if isinstance(profile, dict) else None
    candidates = [selected_asset]
    if isinstance(assets, list):
        scene_assets = [
            asset
            for asset in assets
            if isinstance(asset, dict)
            and asset.get("image_file_id")
            and asset.get("quality_tier") not in VIDEO_ASSET_QUALITY_TIERS
        ]
        scene_assets.sort(
            key=lambda asset: (
                asset.get("pose") != "default",
                asset.get("quality_tier") != "premium_reference",
            )
        )
        candidates.extend(scene_assets)

    checked_ids = set()
    failures = []
    for asset in candidates:
        file_id = str(asset.get("image_file_id") or "").strip()
        if not file_id or file_id in checked_ids:
            continue
        checked_ids.add(file_id)
        try:
            object_id = coerce_object_id(file_id)
            r2_record = (
                await r2_media_index_collection.find_one({"_id": object_id})
                if object_id is not None
                else None
            )
            if r2_record:
                size = int(r2_record.get("size", -1))
                if size < 0 or size > 128 * 1024 * 1024:
                    raise ValueError("Invalid R2 character image size")
                content = await r2_storage.get(r2_record["key"], size)
                if len(content) != size or hashlib.sha256(content).hexdigest() != r2_record.get("sha256"):
                    raise ValueError("R2 character image integrity check failed")
            else:
                file_record = await media_files_files_collection.find_one(
                    {"_id": object_id},
                    {"length": 1, "metadata": 1},
                ) if object_id is not None else None
                file_metadata = (file_record or {}).get("metadata") or {}
                if file_metadata.get("storage") == "r2":
                    size = int((file_record or {}).get("length", -1))
                    if size < 0 or size > 128 * 1024 * 1024:
                        raise ValueError("Invalid legacy R2 character image size")
                    content = await r2_storage.get(
                        r2_storage.legacy_media_object_key(file_id),
                        size,
                    )
                    expected_digest = (
                        file_metadata.get("r2_sha256")
                        or file_metadata.get("sha256")
                    )
                    if (
                        len(content) != size
                        or not expected_digest
                        or hashlib.sha256(content).hexdigest() != expected_digest
                    ):
                        raise ValueError("Legacy R2 character image integrity check failed")
                else:
                    content = await download_gridfs_file(file_id)
            if not content:
                raise ValueError("Character reference image is empty")
            if file_id != str(selected_asset.get("image_file_id") or ""):
                logger.warning(
                    "Using alternate scene image for character %s after preferred asset was unreadable.",
                    profile.get("character_key"),
                )
            return asset, content
        except Exception as exc:
            failures.append(exc)
            logger.warning(
                "Character reference image is unreadable for %s; trying another asset: %s",
                profile.get("character_key"),
                exc,
            )

    raise HfMediaError(
        "No readable character reference image is available. Check the character's saved images."
    ) from (failures[-1] if failures else None)


async def download_profile_motion_sheet(
    profile: Optional[Dict[str, Any]],
) -> tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    asset = select_character_motion_sheet(profile)
    file_id = (asset or {}).get("image_file_id")
    if not file_id:
        return asset, None
    try:
        content = await download_gridfs_file(str(file_id))
    except Exception as exc:
        logger.warning(
            "Character motion sheet download failed for %s: %s",
            (profile or {}).get("character_key"),
            exc,
        )
        return asset, None
    return asset, content


async def download_profile_target_journey_sheet(
    profile: Optional[Dict[str, Any]],
) -> tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    asset = select_character_target_journey_sheet(profile)
    file_id = (asset or {}).get("image_file_id")
    if not file_id:
        return asset, None
    try:
        content = await download_gridfs_file(str(file_id))
    except Exception as exc:
        logger.warning(
            "Character target journey sheet download failed for %s: %s",
            (profile or {}).get("character_key"),
            exc,
        )
        return asset, None
    return asset, content


async def download_profile_run_cycle_sheet(
    profile: Optional[Dict[str, Any]],
) -> tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    asset = select_character_run_cycle_sheet(profile)
    file_id = (asset or {}).get("image_file_id")
    if not file_id:
        return asset, None
    try:
        content = await download_gridfs_file(str(file_id))
    except Exception as exc:
        logger.warning(
            "Character run cycle sheet download failed for %s: %s",
            (profile or {}).get("character_key"),
            exc,
        )
        return asset, None
    return asset, content


async def download_profile_jump_cycle_sheet(
    profile: Optional[Dict[str, Any]],
) -> tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    asset = select_character_jump_cycle_sheet(profile)
    file_id = (asset or {}).get("image_file_id")
    if not file_id:
        return asset, None
    try:
        content = await download_gridfs_file(str(file_id))
    except Exception as exc:
        logger.warning(
            "Character jump cycle sheet download failed for %s: %s",
            (profile or {}).get("character_key"),
            exc,
        )
        return asset, None
    return asset, content


async def download_profile_action_sheet(
    profile: Optional[Dict[str, Any]],
) -> tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    asset = select_character_action_sheet(profile)
    file_id = (asset or {}).get("image_file_id")
    if not file_id:
        return asset, None
    try:
        content = await download_gridfs_file(str(file_id))
    except Exception as exc:
        logger.warning(
            "Character action sheet download failed for %s: %s",
            (profile or {}).get("character_key"),
            exc,
        )
        return asset, None
    return asset, content


async def download_profile_action_cycle_sheet(
    profile: Optional[Dict[str, Any]],
    action: str,
) -> tuple[Optional[Dict[str, Any]], Optional[bytes]]:
    asset = select_character_action_cycle_sheet(profile, action)
    file_id = (asset or {}).get("image_file_id")
    if not file_id:
        return asset, None
    try:
        content = await download_gridfs_file(str(file_id))
    except Exception as exc:
        logger.warning(
            "Character %s cycle sheet download failed for %s: %s",
            action,
            (profile or {}).get("character_key"),
            exc,
        )
        return asset, None
    return asset, content


async def generate_composite_scene(
    *,
    selected_character_asset: Dict[str, Any],
    secondary_character_asset: Optional[Dict[str, Any]] = None,
    genre: Optional[str],
    story_text: str,
    width: int,
    height: int,
    visual_context: Optional[Dict[str, Any]] = None,
    background_asset: Optional[Dict[str, Any]] = None,
    include_video: bool = True,
    character_reference_bytes: Optional[bytes] = None,
    secondary_reference_bytes: Optional[bytes] = None,
    character_name: Optional[str] = None,
    character_description: Optional[str] = None,
    character_style_prompt: Optional[str] = None,
    secondary_character_name: Optional[str] = None,
    secondary_character_description: Optional[str] = None,
    secondary_character_style_prompt: Optional[str] = None,
) -> Dict[str, Any]:
    image_file_id = selected_character_asset.get("image_file_id")
    if not image_file_id:
        raise ValueError("Selected character asset has no GridFS image_file_id.")
    background_asset = background_asset or select_background_asset(
        genre,
        story_text,
        visual_context=visual_context,
    )
    if not background_asset:
        raise FileNotFoundError(f"No local background is available for genre: {genre}")

    secondary_image_file_id = (
        secondary_character_asset.get("image_file_id")
        if secondary_character_asset
        else None
    )
    use_cosmos_video = cosmos_selected()
    use_flux3_scene = flux3_selected()
    use_nvidia_background = flux_selected() and not use_flux3_scene
    downloads = []
    task_indexes = {}

    def add_download(name: str, task: Any) -> None:
        task_indexes[name] = len(downloads)
        downloads.append(task)

    if character_reference_bytes is None:
        add_download("character", download_gridfs_file(str(image_file_id)))
    if not use_nvidia_background:
        add_download("background", asyncio.to_thread(background_asset["path"].read_bytes))
    if include_video and not use_cosmos_video:
        add_download("video_background", asyncio.to_thread(background_asset["video_path"].read_bytes))
    if secondary_image_file_id and secondary_reference_bytes is None:
        add_download("secondary", download_gridfs_file(str(secondary_image_file_id)))
    downloaded = await asyncio.gather(*downloads)
    character_bytes = character_reference_bytes or downloaded[task_indexes["character"]]
    if use_nvidia_background:
        try:
            flux_background = await generate_flux_background(
                story_text=story_text,
                genre=genre,
                width=width,
                height=height,
                visual_context=visual_context,
            )
            background_bytes = flux_background["image_bytes"]
            background_source = "nvidia-flux"
        except HfMediaError as exc:
            if "CONTENT_FILTERED" not in str(exc):
                raise
            logger.warning(
                "NVIDIA FLUX filtered a story background; using the bundled scene background."
            )
            flux_background = None
            background_bytes = await asyncio.to_thread(background_asset["path"].read_bytes)
            background_source = "bundled_asset_content_filter_fallback"
    else:
        background_bytes = downloaded[task_indexes["background"]]
        background_source = "bundled_asset"
        flux_background = None
    used_nvidia_background = flux_background is not None
    video_background_bytes = None
    if include_video and not use_cosmos_video:
        video_background_bytes = downloaded[task_indexes["video_background"]]
    secondary_character_bytes = secondary_reference_bytes
    if secondary_image_file_id and secondary_character_bytes is None:
        secondary_character_bytes = downloaded[task_indexes["secondary"]]
    if use_flux3_scene:
        try:
            generated = await generate_flux3_scene(
                story_text=story_text,
                genre=genre,
                width=width,
                height=height,
                character_name=character_name,
                character_description=character_description,
                character_style_prompt=character_style_prompt,
                character_asset=selected_character_asset,
                secondary_character_name=secondary_character_name,
                secondary_character_description=secondary_character_description,
                secondary_character_style_prompt=secondary_character_style_prompt,
                secondary_character_asset=secondary_character_asset,
                visual_context=visual_context,
            )
        except HfMediaError as exc:
            if "CONTENT_FILTERED" not in str(exc):
                raise
            logger.warning(
                "NVIDIA FLUX 3 filtered a story scene; using the bundled scene artwork."
            )
        else:
            return {
                "image_bytes": generated["image_bytes"],
                "background_bytes": generated["image_bytes"],
                "video_background_bytes": video_background_bytes,
                "character_bytes": None,
                "secondary_character_bytes": None,
                "content_type": generated["content_type"],
                "provider": "nvidia-build",
                "model": generated["model"],
                "inference_provider": "nvidia-build",
                "attempted_providers": [],
                "image_mode": "nvidia_flux3_integrated_scene",
                "background_key": background_asset["key"],
                "background_source": "nvidia-flux3-integrated-scene",
                "video_background_source": background_asset["video_source"],
                "video_background_filename": background_asset["video_path"].name,
                "image_prompt": generated["prompt"],
                "image_parameters": generated["parameters"],
            }
    image_bytes = await asyncio.to_thread(
        compose_story_scene,
        background_bytes,
        character_bytes,
        secondary_character_bytes=secondary_character_bytes,
        effect_tags=(visual_context or {}).get("effect_tags", []),
        prop_tags=(visual_context or {}).get("prop_tags", []),
        width=width,
        height=height,
    )
    return {
        "image_bytes": image_bytes,
        "background_bytes": background_bytes,
        "video_background_bytes": video_background_bytes,
        "character_bytes": character_bytes,
        "secondary_character_bytes": secondary_character_bytes,
        "content_type": "image/png",
        "provider": "nvidia-build+local-composite" if used_nvidia_background else "local-composite",
        "model": (
            "black-forest-labs/FLUX.1-schnell+storybook-asset-compositor-v1"
            if used_nvidia_background
            else "storybook-asset-compositor-v1"
        ),
        "inference_provider": "nvidia-build" if used_nvidia_background else "local",
        "attempted_providers": [],
        "image_mode": (
            "nvidia_flux_background_composite"
            if used_nvidia_background
            else "local_background_filter_fallback_composite"
            if background_source == "bundled_asset_content_filter_fallback"
            else "local_composite"
        ),
        "background_key": background_asset["key"],
        "background_source": background_source,
        "video_background_source": background_asset["video_source"],
        "video_background_filename": background_asset["video_path"].name,
        "image_prompt": (flux_background or {}).get("prompt"),
        "image_parameters": (flux_background or {}).get("parameters"),
    }


async def generate_background_only_scene(
    *,
    genre: Optional[str],
    story_text: str,
    width: int,
    height: int,
    visual_context: Optional[Dict[str, Any]] = None,
    background_asset: Optional[Dict[str, Any]] = None,
    include_video: bool = True,
) -> Dict[str, Any]:
    background_asset = background_asset or select_background_asset(
        genre,
        story_text,
        visual_context=visual_context,
    )
    if not background_asset:
        raise FileNotFoundError(f"No local background is available for genre: {genre}")

    if flux3_selected():
        try:
            flux3_scene = await generate_flux3_scene(
                story_text=story_text,
                genre=genre,
                width=width,
                height=height,
                visual_context=visual_context,
            )
        except HfMediaError as exc:
            if "CONTENT_FILTERED" not in str(exc):
                raise
            logger.warning(
                "NVIDIA FLUX 3 filtered an environment scene; using the bundled background."
            )
            flux3_scene = None
        if flux3_scene:
            video_background_bytes = None
            if include_video and not cosmos_selected():
                video_background_bytes = await asyncio.to_thread(
                    background_asset["video_path"].read_bytes
                )
            return {
                "image_bytes": flux3_scene["image_bytes"],
                "background_bytes": flux3_scene["image_bytes"],
                "video_background_bytes": video_background_bytes,
                "character_bytes": None,
                "secondary_character_bytes": None,
                "content_type": flux3_scene["content_type"],
                "provider": "nvidia-build",
                "model": flux3_scene["model"],
                "inference_provider": "nvidia-build",
                "attempted_providers": [],
                "image_mode": "nvidia_flux3_integrated_scene",
                "background_key": background_asset["key"],
                "background_source": "nvidia-flux3-integrated-scene",
                "video_background_source": background_asset["video_source"],
                "video_background_filename": background_asset["video_path"].name,
                "image_prompt": flux3_scene["prompt"],
                "image_parameters": flux3_scene["parameters"],
            }
    if flux_selected() and not flux3_selected():
        try:
            flux_background = await generate_flux_background(
                story_text=story_text,
                genre=genre,
                width=width,
                height=height,
                visual_context=visual_context,
            )
            background_bytes = flux_background["image_bytes"]
        except HfMediaError as exc:
            if "CONTENT_FILTERED" not in str(exc):
                raise
            logger.warning(
                "NVIDIA FLUX filtered a background-only scene; using the bundled background."
            )
            flux_background = None
            background_bytes = await asyncio.to_thread(background_asset["path"].read_bytes)
    else:
        flux_background = None
        background_bytes = await asyncio.to_thread(background_asset["path"].read_bytes)
    video_background_bytes = None
    if include_video and not cosmos_selected():
        video_background_bytes = await asyncio.to_thread(
            background_asset["video_path"].read_bytes
        )
    image_bytes = await asyncio.to_thread(
        compose_background_scene,
        background_bytes,
        effect_tags=(visual_context or {}).get("effect_tags", []),
        width=width,
        height=height,
    )
    return {
        "image_bytes": image_bytes,
        "background_bytes": background_bytes,
        "video_background_bytes": video_background_bytes,
        "character_bytes": None,
        "secondary_character_bytes": None,
        "content_type": "image/png",
        "provider": "nvidia-build+local-background" if flux_background else "local-background",
        "model": (
            "black-forest-labs/FLUX.1-schnell+storybook-background-compositor-v1"
            if flux_background
            else "storybook-background-compositor-v1"
        ),
        "inference_provider": "nvidia-build" if flux_background else "local",
        "attempted_providers": [],
        "image_mode": "nvidia_flux_background" if flux_background else "local_background_only",
        "background_key": background_asset["key"],
        "background_source": "nvidia-flux" if flux_background else "bundled_asset",
        "video_background_source": background_asset["video_source"],
        "video_background_filename": background_asset["video_path"].name,
        "image_prompt": (flux_background or {}).get("prompt"),
        "image_parameters": (flux_background or {}).get("parameters"),
    }


async def generate_and_store_integrated_media(*, story_text, story_id=None, step_number=None,
                                              genre=None, age=None, character_key=None,
                                              scene_contract=None, include_video=False, seed=None,
                                              job_id=None, owner_user_id=None):
    provider_status = integrated_media_configuration()
    if not provider_status["configured"]:
        raise HfMediaError(provider_status["configuration_error"])
    base_url = (
        (os.getenv("AI_API_BASE_URL") or os.getenv("STORY_API_BASE_URL") or "")
        .strip()
        .rstrip("/")
    )
    started = time.monotonic()
    image_bytes = None
    image_id = None
    image_url = None
    image_result = {}
    story = None
    if story_id:
        story = await stories_collection.find_one(
            {"_id": ObjectId(story_id)}, {"prompt": 1, "title": 1, "characters": 1, "scenes": 1}
        )
    if include_video and story_id and step_number:
        scene = next((s for s in (story or {}).get("scenes", [])
                      if s.get("step_number") == step_number), None)
        if scene and scene.get("image_file_id"):
            image_id = str(scene["image_file_id"])
            image_url = scene.get("image_url") or build_media_file_url(image_id, "image")
            index = await r2_media_index_collection.find_one({"_id": ObjectId(image_id)})
            if index:
                image_bytes = await r2_storage.get(index["key"], int(index["size"]))
            elif scene.get("image_storage") == "r2":
                image_bytes = await r2_storage.get(r2_storage.object_key(story_id, "image", image_id), 10_000_000)
            else:
                image_bytes = await download_gridfs_file(image_id)

    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=15), follow_redirects=False) as client:
        if image_bytes is None:
            profile = await character_profiles_collection.find_one({"character_key": character_key}) if character_key else None
            context = {"character_key": character_key or "", "name": (profile or {}).get("name", ""),
                       "description": (profile or {}).get("description", ""),
                       "story_characters": (story or {}).get("characters") or {},
                       "story_prompt": (story or {}).get("prompt") or (story or {}).get("title") or ""}
            try:
                response = await client.post(f"{base_url}/story/image", json={"story_text": story_text,
                    "genre": genre or "판타지", "age": age or "어린이", "character_key": character_key or "",
                    "character_context": context})
                response.raise_for_status()
                image_result = response.json()
                image_bytes = base64.b64decode(image_result.get("image_b64", ""), validate=True)
                if not image_bytes or len(image_bytes) > 10_000_000:
                    raise ValueError("Invalid image payload")
            except Exception as error:
                status_code = getattr(getattr(error, "response", None), "status_code", None)
                reason = f"HTTP {status_code}" if status_code else type(error).__name__
                logger.exception(
                    "Integrated illustration generation failed for job %s (host=%s).",
                    job_id,
                    urlsplit(base_url).hostname or "unknown",
                )
                raise HfMediaError(
                    f"통합 서버 삽화 생성 실패 ({reason}). "
                    "DB 서버의 AI_API_BASE_URL과 통합 서버 상태를 확인하세요."
                ) from error
            saved = await upload_generated_media_file(content=image_bytes, content_type="image/png", media_kind="image",
                story_id=story_id, owner_user_id=owner_user_id, step_number=step_number, job_id=job_id,
                provider=str(image_result.get("provider") or "integrated-server")[:100],
                model=str(image_result.get("model") or "unknown")[:200])
            image_id, image_url = saved["file_id"], saved["url"]

        video_id = video_url = video_error = None
        video_payload = {}
        if include_video and cosmos_selected():
            try:
                video_payload = await generate_cosmos_video(
                    image_bytes=image_bytes,
                    prompt=story_text,
                    num_frames=120,
                    source_fps=24,
                    seed=seed,
                )
                saved = await upload_generated_media_file(
                    content=video_payload["video_bytes"],
                    content_type=video_payload["content_type"],
                    media_kind="video",
                    story_id=story_id,
                    owner_user_id=owner_user_id,
                    step_number=step_number,
                    job_id=job_id,
                    provider=video_payload["provider"],
                    model=video_payload["model"],
                )
                video_id, video_url = saved["file_id"], saved["url"]
            except Exception as error:
                logger.exception("NVIDIA scene video generation failed for job %s", job_id)
                video_error = f"장면 영상 생성 실패: {error}"
        if include_video and not cosmos_selected():
            try:
                video_base = os.getenv("VIDEO_API_BASE_URL", "").strip().rstrip("/")
                if not video_base or urlsplit(video_base).scheme not in {"http", "https"}:
                    raise ValueError("VIDEO_API_BASE_URL is not configured")
                video_token = os.getenv("VIDEO_API_TOKEN", "").strip()
                if not video_token:
                    raise ValueError("VIDEO_API_TOKEN is not configured")
                video_headers = {"X-Video-Token": video_token}
                response = await client.post(f"{video_base}/story/video/jobs", headers=video_headers, timeout=30, json={
                    "image_b64": base64.b64encode(image_bytes).decode("ascii"),
                    "action": "Move naturally and gently, keep the eyes open without blinking, preserve the character and illustration."})
                response.raise_for_status()
                video_job_id = response.json().get("job_id", "")
                if not isinstance(video_job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", video_job_id):
                    raise ValueError("Invalid video job ID")
                deadline = time.monotonic() + 1860
                transient_errors = 0
                while time.monotonic() < deadline:
                    await asyncio.sleep(3)
                    try:
                        response = await client.get(
                            f"{video_base}/story/video/jobs/{video_job_id}",
                            headers=video_headers, timeout=30,
                        )
                        response.raise_for_status()
                        transient_errors = 0
                    except httpx.TransportError:
                        transient_errors += 1
                        if transient_errors >= 5:
                            raise
                        continue
                    job_result = response.json()
                    if job_result.get("status") == "completed":
                        video_payload = job_result.get("result") or {}
                        break
                    if job_result.get("status") == "failed":
                        raise RuntimeError(job_result.get("error") or "Video generation failed")
                    if job_result.get("status") not in {"queued", "running"}:
                        raise ValueError("Invalid video job status")
                else:
                    raise TimeoutError("Video generation exceeded 31 minutes")
                video = base64.b64decode(video_payload.get("video_b64", ""), validate=True)
                if len(video) < 12 or len(video) > 30_000_000 or video[4:8] != b"ftyp":
                    raise ValueError("Invalid video payload")
                saved = await upload_generated_media_file(content=video, content_type="video/mp4", media_kind="video",
                    story_id=story_id, owner_user_id=owner_user_id, step_number=step_number, job_id=job_id,
                    provider=video_payload.get("provider", "ltxv-t4"), model=video_payload.get("model", "ltxv-2b-0.9.8"))
                video_id, video_url = saved["file_id"], saved["url"]
            except Exception as error:
                logger.exception("Scene video generation failed for job %s", job_id)
                video_error = f"장면 영상 생성 실패: {type(error).__name__}: {error}"

    scene_saved = False
    if story_id and step_number is not None:
        scene_saved = await persist_scene_media(story_id=story_id, step_number=step_number,
            scene_contract=scene_contract, image_url=image_url, image_file_id=image_id,
            video_url=video_url, video_file_id=video_id, media_job_id=job_id,
            media_status="partial" if video_error else "completed", media_error=video_error,
            expected_media_job_id=job_id)
    image_provider = str(image_result.get("provider") or "existing-image")[:100]
    image_model = str(image_result.get("model") or "unknown")[:200]
    metadata = {"image_model": image_model, "provider": image_provider,
                "video_model": video_payload.get("model", "ltxv-2b-0.9.8") if video_url else None,
                "video_provider": video_payload.get("provider", "ltxv-t4") if video_url else None,
                "video_pipeline": ("cosmos3-nano-image-to-video" if cosmos_selected() else "ltxv-image-to-video") if include_video else None,
                "video_status": "failed" if video_error else "completed" if video_url else "not_requested",
                "video_error": video_error, "include_video_requested": include_video,
                "elapsed_seconds": round(time.monotonic() - started, 2)}
    result = {"job_id": job_id, "prompt_id": job_id, "provider": image_provider,
              "image_file_id": image_id, "image_url": image_url, "video_file_id": video_id,
              "video_url": video_url, "saved": scene_saved, "metadata": metadata}
    return {**result, "result": result, "scene_saved": scene_saved}


async def generate_and_store_backend_media(
    *,
    story_text: str,
    story_id: Optional[str] = None,
    step_number: Optional[int] = None,
    genre: Optional[str] = None,
    age: Optional[str] = None,
    character_key: Optional[str] = None,
    scene_contract: Optional[Dict[str, Any]] = None,
    include_video: bool = False,
    width: int = 512,
    height: int = 512,
    flux_steps: int = 1,
    video_width: int = 960,
    video_height: int = 480,
    num_frames: int = 180,
    video_steps: int = 2,
    frame_rate: Optional[int] = None,
    seed: Optional[int] = None,
    job_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
) -> Dict[str, Any]:
    started_at = time.monotonic()
    provided_contract = normalize_scene_contract(
        scene_contract,
        character_key=character_key,
        source="explicit" if scene_contract else "derived",
    )
    if scene_contract is not None and not provided_contract["valid"]:
        fallback_contract, _ = use_solo_scene_when_partner_unavailable(
            provided_contract, {}
        )
        if fallback_contract["valid"]:
            scene_contract = {
                **scene_contract,
                "action": fallback_contract["action"],
                "requires_partner": False,
            }
            provided_contract = normalize_scene_contract(
                scene_contract,
                character_key=character_key,
                source="explicit",
            )
    if scene_contract is not None and not provided_contract["valid"]:
        raise HfMediaError(
            "Scene contract contains unsupported values: "
            + ", ".join(provided_contract["validation_errors"])
        )
    contract_character_key = provided_contract.get("character_key")
    if character_key and contract_character_key and (
        str(character_key).strip().lower() != str(contract_character_key).strip().lower()
    ):
        raise HfMediaError(
            "Scene contract character_key does not match the selected character."
        )
    if not character_key and contract_character_key:
        character_key = contract_character_key
    if (
        os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated"
        and not flux_selected()
    ):
        return await generate_and_store_integrated_media(
            story_text=story_text,
            story_id=story_id,
            step_number=step_number,
            genre=genre,
            age=age,
            character_key=character_key,
            scene_contract=scene_contract,
            include_video=include_video,
            seed=seed,
            job_id=job_id,
            owner_user_id=owner_user_id,
        )

    story_cast = await load_story_cast(story_id)
    visual_context: Dict[str, Any] = {}
    try:
        visual_context = await load_visual_context(story_text)
    except Exception:
        logger.exception(
            "Visual vocabulary matching failed for media job %s; using base selection.",
            job_id,
        )
    if scene_contract is not None:
        visual_context = apply_scene_contract(visual_context, provided_contract)
    action_semantics = visual_context.get("action_semantics") or {}
    environment_only = action_semantics.get("participant_count") == 0
    story_cast_member = None
    if not environment_only:
        requested_key = str(character_key or "").strip().lower()
        if requested_key:
            story_cast_member = next(
                (
                    member
                    for member in story_cast
                    if isinstance(member, dict)
                    and str(member.get("character_key") or "").strip().lower()
                    == requested_key
                ),
                None,
            )
        if story_cast_member is None and not requested_key:
            story_cast_member = select_story_cast_member(
                story_cast,
                story_text,
            )
    if story_id and not environment_only and not story_cast:
        raise HfMediaError(
            "Story character selection is not initialized. Save the selected cast before generating media."
        )
    if story_id and not environment_only and (
        not story_cast_member or not story_cast_member.get("character_key")
    ):
        raise HfMediaError(
            "The story does not have a usable selected character profile."
        )
    if story_cast_member and story_cast_member.get("character_key"):
        story_character_key = str(story_cast_member["character_key"])
        if character_key and character_key.strip().lower() != story_character_key.strip().lower():
            raise HfMediaError(
                "Selected character does not match the story's locked character."
            )
        character_key = story_character_key
    if not story_id and not character_key and not environment_only:
        raise HfMediaError(
            "Character scenes require a selected character profile when no story is provided."
        )
    character_profile = await load_active_character_profile(
        character_key,
        None if environment_only else genre,
    )
    if character_key and not character_profile:
        raise HfMediaError(f"Active character profile not found: {character_key}")
    selected_background_asset = select_background_asset(
        genre,
        story_text,
        visual_context=visual_context,
    )
    asset_motion_plan = build_video_motion_plan(
        story_text=story_text,
        scene_action=provided_contract.get("action"),
        scene_target=provided_contract.get("target"),
        directionality=provided_contract.get("background_direction"),
        action_tags=visual_context.get("action_tags", []),
        effect_tags=visual_context.get("effect_tags", []),
        motion_modifier_tags=visual_context.get("motion_modifier_tags", []),
        required_props=(
            visual_context.get("prop_tags", [])
            or provided_contract.get("required_props", [])
        ),
        visual_anchor=provided_contract.get("visual_anchor"),
        background_key=(selected_background_asset or {}).get("key"),
        action_semantics=visual_context.get("action_semantics", {}),
        ensemble_profile=visual_context.get("ensemble_profile") or {},
    )
    selected_character_asset = select_character_asset(
        character_profile,
        story_text,
        visual_context=visual_context,
        preferred_pose=asset_motion_plan.get("preferred_asset_pose"),
        preferred_emotion=asset_motion_plan.get("preferred_asset_emotion"),
        prefer_premium_reference=True,
    )
    if not environment_only and not selected_character_asset:
        raise HfMediaError(
            "The selected character profile has no usable scene asset. "
            "Generation stopped to preserve character identity."
        )
    secondary_story_cast_member = select_scene_partner(
        story_cast,
        story_cast_member,
        str(asset_motion_plan.get("action") or ""),
        requires_partner=asset_motion_plan.get("requires_partner") or None,
    )
    secondary_character_profile = None
    secondary_character_asset = None
    if selected_character_asset:
        secondary_character_key = (secondary_story_cast_member or {}).get(
            "character_key"
        )
        if secondary_character_key:
            secondary_character_profile = await load_active_character_profile(
                str(secondary_character_key),
                genre,
            )
        if (
            asset_motion_plan.get("requires_partner")
            and not secondary_character_profile
            and not story_id
        ):
            secondary_character_profile = await load_semantic_partner_profile(
                (character_profile or {}).get("character_key"),
                genre,
            )
            if secondary_character_profile:
                secondary_story_cast_member = {
                    "role": asset_motion_plan.get("partner_role") or "partner",
                    "name": secondary_character_profile.get("name"),
                    "character_key": secondary_character_profile.get(
                        "character_key"
                    ),
                    "selection_source": "semantic_auto",
                }
        secondary_preferences = {
            "battle": ("default", "angry"),
            "rescue": ("default", "sad"),
            "interaction": ("talking", "friendly"),
            "conversation": ("talking", "friendly"),
        }
        secondary_pose, secondary_emotion = secondary_preferences.get(
            str(asset_motion_plan.get("action") or ""),
            (None, None),
        )
        secondary_character_asset = select_character_asset(
            secondary_character_profile,
            story_text,
            visual_context=visual_context,
            preferred_pose=secondary_pose,
            preferred_emotion=secondary_emotion,
            prefer_premium_reference=True,
        )

    selected_character_reference_bytes = None
    if selected_character_asset:
        selected_character_asset, selected_character_reference_bytes = (
            await download_character_reference_asset(
                character_profile,
                selected_character_asset,
            )
        )
    secondary_character_reference_bytes = None
    if secondary_character_asset and secondary_character_profile:
        secondary_character_asset, secondary_character_reference_bytes = (
            await download_character_reference_asset(
                secondary_character_profile,
                secondary_character_asset,
            )
        )

    resolved_scene_contract = resolve_scene_contract(
        story_text=story_text,
        visual_context=visual_context,
        motion_plan=asset_motion_plan,
        character_key=character_key,
        explicit=scene_contract,
    )
    resolved_scene_contract = bind_scene_contract_participants(
        resolved_scene_contract,
        primary_member=story_cast_member,
        secondary_member=secondary_story_cast_member,
        story_cast=story_cast,
        environment_only=environment_only,
    )
    if not secondary_character_asset:
        resolved_scene_contract, asset_motion_plan = use_solo_scene_when_partner_unavailable(
            resolved_scene_contract, asset_motion_plan
        )
    if not resolved_scene_contract["valid"]:
        raise HfMediaError(
            "Scene contract could not be resolved: "
            + ", ".join(resolved_scene_contract["validation_errors"])
        )
    if resolved_scene_contract["action"] != asset_motion_plan["action"]:
        raise HfMediaError(
            "Scene contract action and motion plan disagree; media generation was stopped."
        )

    # Keep the selected face/reference anchor attached to every scene asset.
    character_identity_context = {}
    if character_profile:
        profile_anchor = identity_context_from_profile(character_profile)
        character_identity_context = build_character_identity_context(
            character_key=character_profile.get("character_key"),
            face_asset=profile_anchor.get("face_asset"),
            image_file_id=profile_anchor.get("image_file_id"),
            asset_version=profile_anchor.get("asset_version"),
            fingerprint=profile_anchor.get("asset_fingerprint"),
            asset=selected_character_asset,
            profile=character_profile,
        )
        selected_character_asset = with_character_identity(
            selected_character_asset,
            character_identity_context,
        )

    secondary_character_identity_context = {}
    if secondary_character_profile:
        profile_anchor = identity_context_from_profile(secondary_character_profile)
        secondary_character_identity_context = build_character_identity_context(
            character_key=secondary_character_profile.get("character_key"),
            face_asset=profile_anchor.get("face_asset"),
            image_file_id=profile_anchor.get("image_file_id"),
            asset_version=profile_anchor.get("asset_version"),
            fingerprint=profile_anchor.get("asset_fingerprint"),
            asset=secondary_character_asset,
            profile=secondary_character_profile,
        )
        secondary_character_asset = with_character_identity(
            secondary_character_asset,
            secondary_character_identity_context,
        )
    if (
        include_video
        and asset_motion_plan.get("requires_partner")
        and not secondary_character_asset
    ):
        source_word = asset_motion_plan.get("semantic_source_word") or "This action"
        raise HfMediaError(
            f"{source_word} requires two active character profiles for video generation."
    )
    composite_error = None
    if environment_only:
        try:
            generated = await generate_background_only_scene(
                genre=genre,
                story_text=story_text,
                width=width,
                height=height,
                visual_context=visual_context,
                background_asset=selected_background_asset,
                include_video=include_video,
                character_name=(character_profile or {}).get("name"),
                character_description=(character_profile or {}).get("description"),
                character_style_prompt=(character_profile or {}).get("style_prompt"),
                secondary_character_name=(secondary_character_profile or {}).get("name"),
                secondary_character_description=(secondary_character_profile or {}).get("description"),
                secondary_character_style_prompt=(secondary_character_profile or {}).get("style_prompt"),
            )
        except Exception as exc:
            composite_error = str(exc)
            logger.warning(
                "Local environment composition failed for media job %s; using HF fallback: %s",
                job_id,
                composite_error,
            )
            generated = await generate_hf_fairytale_image(
                story_text=story_text,
                genre=genre,
                age=age,
                character_action_hint=build_character_action_hint(
                    None,
                    visual_context=visual_context,
                ),
                width=width,
                height=height,
                steps=flux_steps,
                seed=seed,
            )
            generated["image_mode"] = "hf_environment_fallback"
    elif selected_character_asset:
        try:
            generated = await generate_composite_scene(
                selected_character_asset=selected_character_asset,
                secondary_character_asset=secondary_character_asset,
                character_reference_bytes=selected_character_reference_bytes,
                secondary_reference_bytes=secondary_character_reference_bytes,
                genre=genre,
                story_text=story_text,
                width=width,
                height=height,
                visual_context=visual_context,
                background_asset=selected_background_asset,
                include_video=include_video,
            )
        except HfMediaError:
            logger.exception(
                "Image provider failed during character-preserving composition for job %s.",
                job_id,
            )
            raise
        except Exception as exc:
            composite_error = str(exc)
            logger.exception(
                "Character-preserving composition failed for media job %s.",
                job_id,
            )
            raise HfMediaError(
                "Character-preserving scene composition failed; retry the media job."
            ) from exc
    else:
        raise HfMediaError(
            "Character-preserving image generation requires a selected scene asset."
        )

    video_generated = None
    video_error = None
    video_task = None
    character_motion_sheet_asset = None
    secondary_motion_sheet_asset = None
    character_target_journey_sheet_asset = None
    character_run_cycle_sheet_asset = None
    character_jump_cycle_sheet_asset = None
    character_action_sheet_asset = None
    character_battle_cycle_sheet_asset = None
    character_magic_cycle_sheet_asset = None
    character_interaction_cycle_sheet_asset = None
    character_sit_cycle_sheet_asset = None
    character_stand_cycle_sheet_asset = None
    character_crawl_cycle_sheet_asset = None
    character_climb_cycle_sheet_asset = None
    character_motion_sheet_bytes = None
    secondary_motion_sheet_bytes = None
    character_target_journey_sheet_bytes = None
    character_run_cycle_sheet_bytes = None
    character_jump_cycle_sheet_bytes = None
    character_action_sheet_bytes = None
    character_battle_cycle_sheet_bytes = None
    character_magic_cycle_sheet_bytes = None
    character_interaction_cycle_sheet_bytes = None
    character_sit_cycle_sheet_bytes = None
    character_stand_cycle_sheet_bytes = None
    character_crawl_cycle_sheet_bytes = None
    character_climb_cycle_sheet_bytes = None
    action_fx_sheet_bytes = None
    motion_asset_load_names: list[str] = []
    if include_video and cosmos_selected():
        video_task = lambda: generate_cosmos_video(
            image_bytes=generated["image_bytes"],
            prompt=story_text,
            num_frames=num_frames,
            source_fps=frame_rate or 24,
            seed=seed,
        )
    if include_video and not cosmos_selected():
        planned_action = str(asset_motion_plan.get("action") or "")
        pace = str(asset_motion_plan.get("pace") or "walk")
        dedicated_cycle_action = (
            pace
            if planned_action == "journey" and pace in {"crawl", "climb"}
            else "interaction" if planned_action == "rescue" else planned_action
        )
        dedicated_cycle_actions = (
            (dedicated_cycle_action,)
            if dedicated_cycle_action in {
                "battle", "magic", "interaction", "sit", "stand", "crawl", "climb",
            }
            else ()
        )
        dedicated_asset_available = bool(
            dedicated_cycle_actions
            and select_character_action_cycle_sheet(
                character_profile,
                dedicated_cycle_action,
            )
        )
        action_asset_available = bool(
            planned_action in {"wave", "magic", "battle", "rescue", "investigate", "interaction"}
            and select_character_action_sheet(character_profile)
        )
        target_asset_available = bool(
            planned_action == "journey"
            and pace in {"walk", "run"}
            and (asset_motion_plan.get("target") != "scene" or prefers_rear_journey(asset_motion_plan))
            and select_character_target_journey_sheet(character_profile)
        )
        run_asset_available = bool(
            planned_action == "journey"
            and pace in {"walk", "run"}
            and select_character_run_cycle_sheet(character_profile)
        )
        jump_asset_available = bool(
            planned_action == "jump"
            and select_character_jump_cycle_sheet(character_profile)
        )
        use_dedicated_asset = dedicated_asset_available
        use_action_asset = not use_dedicated_asset and action_asset_available
        use_run_asset = bool(
            not use_dedicated_asset
            and not use_action_asset
            and run_asset_available
            and (pace == "run" or not target_asset_available)
        )
        use_target_asset = bool(
            not use_dedicated_asset
            and not use_action_asset
            and (not use_run_asset or prefers_rear_journey(asset_motion_plan))
            and target_asset_available
        )
        use_jump_asset = bool(
            not use_dedicated_asset
            and not use_action_asset
            and jump_asset_available
        )
        use_generic_asset = not any(
            (use_dedicated_asset, use_action_asset, use_run_asset, use_target_asset, use_jump_asset)
        )
        load_secondary_motion = bool(
            secondary_character_profile and planned_action != "interaction"
        )
        action_fx_path = (
            Path(__file__).resolve().parent.parent
            / "assets"
            / "effects"
            / "action_fx_sheet_v23.png"
        )
        if planned_action in {
            "journey", "jump", "magic", "battle", "rescue", "interaction",
        } and action_fx_path.is_file():
            action_fx_sheet_bytes = await asyncio.to_thread(action_fx_path.read_bytes)
        motion_jobs = []

        def add_motion_job(name: str, coroutine):
            motion_jobs.append((name, coroutine))

        if use_generic_asset:
            add_motion_job("generic", download_profile_motion_sheet(character_profile))
        if load_secondary_motion:
            add_motion_job(
                "secondary",
                download_profile_motion_sheet(secondary_character_profile),
            )
        if use_target_asset:
            add_motion_job(
                "target",
                download_profile_target_journey_sheet(character_profile),
            )
        if use_run_asset:
            add_motion_job("run", download_profile_run_cycle_sheet(character_profile))
        if use_jump_asset:
            add_motion_job("jump", download_profile_jump_cycle_sheet(character_profile))
        if use_action_asset:
            add_motion_job("action", download_profile_action_sheet(character_profile))
        if use_dedicated_asset:
            add_motion_job(
                f"cycle:{dedicated_cycle_action}",
                download_profile_action_cycle_sheet(
                    character_profile,
                    dedicated_cycle_action,
                ),
            )

        motion_sheet_results = await asyncio.gather(
            *(coroutine for _, coroutine in motion_jobs)
        )
        motion_asset_load_names = [name for name, _ in motion_jobs]
        for (name, _), result in zip(motion_jobs, motion_sheet_results):
            asset, content = result
            if name == "generic":
                character_motion_sheet_asset, character_motion_sheet_bytes = asset, content
            elif name == "secondary":
                secondary_motion_sheet_asset, secondary_motion_sheet_bytes = asset, content
            elif name == "target":
                character_target_journey_sheet_asset, character_target_journey_sheet_bytes = asset, content
            elif name == "run":
                character_run_cycle_sheet_asset, character_run_cycle_sheet_bytes = asset, content
            elif name == "jump":
                character_jump_cycle_sheet_asset, character_jump_cycle_sheet_bytes = asset, content
            elif name == "action":
                character_action_sheet_asset, character_action_sheet_bytes = asset, content
            elif name == f"cycle:{dedicated_cycle_action}":
                cycle_asset, cycle_bytes = asset, content
                action = dedicated_cycle_action
                if action == "battle":
                    character_battle_cycle_sheet_asset = cycle_asset
                    character_battle_cycle_sheet_bytes = cycle_bytes
                elif action == "magic":
                    character_magic_cycle_sheet_asset = cycle_asset
                    character_magic_cycle_sheet_bytes = cycle_bytes
                elif action == "interaction":
                    character_interaction_cycle_sheet_asset = cycle_asset
                    character_interaction_cycle_sheet_bytes = cycle_bytes
                elif action == "sit":
                    character_sit_cycle_sheet_asset = cycle_asset
                    character_sit_cycle_sheet_bytes = cycle_bytes
                elif action == "stand":
                    character_stand_cycle_sheet_asset = cycle_asset
                    character_stand_cycle_sheet_bytes = cycle_bytes
                elif action == "crawl":
                    character_crawl_cycle_sheet_asset = cycle_asset
                    character_crawl_cycle_sheet_bytes = cycle_bytes
                elif action == "climb":
                    character_climb_cycle_sheet_asset = cycle_asset
                    character_climb_cycle_sheet_bytes = cycle_bytes
        selected_motion_asset = next(
            (
                asset
                for asset in (
                    character_jump_cycle_sheet_asset,
                    character_battle_cycle_sheet_asset,
                    character_magic_cycle_sheet_asset,
                    character_interaction_cycle_sheet_asset,
                    character_sit_cycle_sheet_asset,
                    character_stand_cycle_sheet_asset,
                    character_crawl_cycle_sheet_asset,
                    character_climb_cycle_sheet_asset,
                    character_action_sheet_asset,
                    character_run_cycle_sheet_asset,
                    character_target_journey_sheet_asset,
                    character_motion_sheet_asset,
                )
                if asset
            ),
            None,
        )
        selected_quality_tier = str(
            (selected_motion_asset or {}).get("quality_tier") or ""
        )
        version_match = re.search(r"(_v\d+)$", selected_quality_tier)
        motion_asset_version = version_match.group(1)[1:] if version_match else None
        video_task = lambda: generate_hf_fairytale_video(
            image_bytes=(
                generated["image_bytes"]
                if cosmos_selected()
                else (
                    generated.get("video_background_bytes")
                    if environment_only
                    else generated["image_bytes"]
                )
            ) or generated["image_bytes"],
            story_text=story_text,
            genre=genre,
            age=age,
            width=video_width,
            height=video_height,
            num_frames=num_frames,
            steps=video_steps,
            seed=seed,
            frame_rate=frame_rate,
            motion_context={
                "background_bytes": (
                    generated.get("video_background_bytes")
                    or generated.get("background_bytes")
                ),
                "character_bytes": generated.get("character_bytes"),
                "secondary_character_bytes": generated.get("secondary_character_bytes"),
                "character_motion_sheet_bytes": character_motion_sheet_bytes,
                "secondary_character_motion_sheet_bytes": secondary_motion_sheet_bytes,
                "character_target_journey_sheet_bytes": (
                    character_target_journey_sheet_bytes
                ),
                "character_run_cycle_sheet_bytes": character_run_cycle_sheet_bytes,
                "character_jump_cycle_sheet_bytes": character_jump_cycle_sheet_bytes,
                "character_action_sheet_bytes": character_action_sheet_bytes,
                "character_battle_cycle_sheet_bytes": character_battle_cycle_sheet_bytes,
                "character_magic_cycle_sheet_bytes": character_magic_cycle_sheet_bytes,
                "character_interaction_cycle_sheet_bytes": (
                    character_interaction_cycle_sheet_bytes
                ),
                "character_sit_cycle_sheet_bytes": character_sit_cycle_sheet_bytes,
                "character_stand_cycle_sheet_bytes": character_stand_cycle_sheet_bytes,
                "character_crawl_cycle_sheet_bytes": character_crawl_cycle_sheet_bytes,
                "character_climb_cycle_sheet_bytes": character_climb_cycle_sheet_bytes,
                "motion_asset_version": motion_asset_version,
                "action_fx_sheet_bytes": action_fx_sheet_bytes,
                "character_key": (character_profile or {}).get("character_key"),
                "secondary_character_key": (
                    secondary_character_profile or {}
                ).get("character_key"),
                "character_pose": (
                    selected_character_asset.get("pose")
                    if selected_character_asset
                    else None
                ),
                "action_tags": visual_context.get("action_tags", []),
                "effect_tags": visual_context.get("effect_tags", []),
                "motion_modifier_tags": visual_context.get(
                    "motion_modifier_tags", []
                ),
                "action_semantics": visual_context.get("action_semantics", {}),
                "ensemble_profile": visual_context.get("ensemble_profile") or {},
                "scene_contract": resolved_scene_contract,
                "background_key": generated.get("background_key"),
                "motion_focus": visual_context.get("motion_focus", "character"),
            },
        )

    identity_metadata = {
        key: value
        for key, value in {
            "character_key": (character_profile or {}).get("character_key"),
            "asset_fingerprint": character_identity_context.get(
                "asset_fingerprint"
            ),
        }.items()
        if value
    }
    image_quality_report = inspect_generated_media(
        generated["image_bytes"],
        content_type=generated["content_type"],
        metadata=identity_metadata,
        expected_character_key=(character_profile or {}).get("character_key"),
        expected_asset_fingerprint=character_identity_context.get(
            "asset_fingerprint"
        ),
    )
    if not image_quality_report["passed"]:
        reasons = ", ".join(
            str(reason.get("code"))
            for reason in image_quality_report.get("reasons", [])
        )
        raise HfMediaError(
            f"Generated image failed the quality gate: {reasons or 'unknown_error'}"
        )

    image_file = await upload_generated_media_file(
        content=generated["image_bytes"],
        content_type=generated["content_type"],
        media_kind="image",
        job_id=job_id,
        story_id=story_id,
        owner_user_id=owner_user_id,
        step_number=step_number,
        provider=generated["provider"],
        model=generated["model"],
        extra_metadata={
            "character_key": (character_profile or {}).get("character_key"),
            "asset_fingerprint": character_identity_context.get(
                "asset_fingerprint"
            ),
            "asset_version": character_identity_context.get("asset_version"),
            "quality_gate_passed": True,
        },
    )

    video_quality_report = None
    if video_task is not None:
        try:
            video_generated = await video_task()
            video_quality_report = inspect_generated_media(
                video_generated["video_bytes"],
                content_type=video_generated["content_type"],
                metadata=identity_metadata,
                expected_character_key=(character_profile or {}).get(
                    "character_key"
                ),
                expected_asset_fingerprint=character_identity_context.get(
                    "asset_fingerprint"
                ),
                thresholds=(
                    {"min_motion_score": 0.0}
                    if str(asset_motion_plan.get("action") or "")
                    in {"idle", "sit", "stand"}
                    else None
                ),
            )
            if not video_quality_report["passed"]:
                reasons = ", ".join(
                    str(reason.get("code"))
                    for reason in video_quality_report.get("reasons", [])
                )
                video_error = (
                    "Video failed the quality gate: "
                    f"{reasons or 'unknown_error'}"
                )
                video_generated = None
        except HfMediaError as exc:
            video_error = str(exc)
            logger.warning("Video generation failed for media job %s: %s", job_id, video_error)
        except Exception as exc:
            video_error = str(exc)
            logger.exception("Unexpected video generation failure for media job %s.", job_id)

    image_file_id = image_file["file_id"]
    image_url = image_file["url"]
    video_file_id = None
    video_url = None
    if video_generated is not None:
        video_file = await upload_generated_media_file(
            content=video_generated["video_bytes"],
            content_type=video_generated["content_type"],
            media_kind="video",
            job_id=job_id,
            story_id=story_id,
            owner_user_id=owner_user_id,
            step_number=step_number,
            provider=video_generated["provider"],
            model=video_generated["model"],
            extra_metadata={
                "character_key": (character_profile or {}).get("character_key"),
                "asset_fingerprint": character_identity_context.get(
                    "asset_fingerprint"
                ),
                "asset_version": character_identity_context.get("asset_version"),
                "quality_gate_passed": bool(
                    video_quality_report and video_quality_report["passed"]
                ),
            },
        )
        video_file_id = video_file["file_id"]
        video_url = video_file["url"]

    scene_saved = False
    if story_id is not None and step_number is not None:
        scene_media_status = (
            "partial" if include_video and not video_url else "completed"
        )
        scene_saved = await persist_scene_media(
            story_id=story_id,
            step_number=step_number,
            scene_contract=resolved_scene_contract,
            image_url=image_url,
            video_url=video_url,
            image_file_id=image_file_id,
            video_file_id=video_file_id,
            media_job_id=job_id,
            media_status=scene_media_status,
            media_error=video_error if scene_media_status == "partial" else None,
            expected_media_job_id=job_id,
        )

    elapsed_seconds = round(time.monotonic() - started_at, 2)
    video_status = "not_requested"
    if include_video:
        video_status = "completed" if video_url else "failed"
    metadata = {
        "image_model": generated["model"],
        "character_key": (character_profile or {}).get("character_key"),
        "character_name": (character_profile or {}).get("name"),
        "story_cast_role": (story_cast_member or {}).get("role"),
        "character_selection_source": (
            (story_cast_member or {}).get("selection_source")
        ),
        "story_character_name": (story_cast_member or {}).get("name"),
        "story_character_description": (story_cast_member or {}).get(
            "source_description"
        ),
        "character_identity_locked": bool(story_cast_member),
        "character_identity_context": character_identity_context or None,
        "secondary_character_identity_context": (
            secondary_character_identity_context or None
        ),
        "character_asset_version": character_identity_context.get(
            "asset_version"
        ),
        "character_asset_fingerprint": character_identity_context.get(
            "asset_fingerprint"
        ),
        "quality_gate": {
            "image": image_quality_report,
            "video": video_quality_report,
            "status": (
                "passed"
                if image_quality_report.get("passed")
                and (video_quality_report is None or video_quality_report.get("passed"))
                else "partial"
            ),
        },
        "scene_contract": resolved_scene_contract,
        "contract_validation": {
            "character_locked": bool(
                (character_profile or {}).get("character_key")
                and (
                    not story_cast_member
                    or story_cast_member.get("character_key")
                    == (character_profile or {}).get("character_key")
                )
            ),
            "action_locked": resolved_scene_contract["action"]
            == asset_motion_plan["action"],
            "direction_locked": bool(
                resolved_scene_contract.get("background_direction")
            ),
            "required_props_declared": bool(
                resolved_scene_contract.get("required_props")
            ),
            "status": "metadata_only",
            "pixel_validation": "not_run",
        },
        "character_asset_count": len((character_profile or {}).get("assets", [])),
        "selected_character_asset": (
            {
                "pose": selected_character_asset.get("pose"),
                "emotion": selected_character_asset.get("emotion"),
                "image_file_id": selected_character_asset.get("image_file_id"),
                "image_url": selected_character_asset.get("image_url"),
                "asset_version": selected_character_asset.get("asset_version"),
                "asset_fingerprint": selected_character_asset.get(
                    "asset_fingerprint"
                ),
            }
            if selected_character_asset
            else None
        ),
        "image_provider": generated.get("inference_provider"),
        "image_provider_attempts": generated.get("attempted_providers", []),
        "image_mode": generated.get("image_mode", "hf_full_scene"),
        "environment_only": environment_only,
        "background_key": generated.get("background_key"),
        "background_source": generated.get("background_source"),
        "video_background_source": generated.get("video_background_source"),
        "video_background_filename": generated.get("video_background_filename"),
        "composite_fallback_error": composite_error,
        "visual_vocabulary": {
            "matched_words": visual_context.get("matched_words", []),
            "background_keys": visual_context.get("background_keys", []),
            "action_tags": visual_context.get("action_tags", []),
            "action_semantics": visual_context.get("action_semantics", {}),
            "ensemble_profile": visual_context.get("ensemble_profile") or {},
            "emotion_tags": visual_context.get("emotion_tags", []),
            "effect_tags": visual_context.get("effect_tags", []),
            "prop_tags": visual_context.get("prop_tags", []),
            "motion_modifier_tags": visual_context.get(
                "motion_modifier_tags", []
            ),
            "match_score": visual_context.get("match_score", 0),
        },
        "video_model": video_generated["model"] if video_generated else None,
        "video_provider": video_generated["provider"] if video_generated else None,
        "provider": generated["provider"],
        "elapsed_seconds": elapsed_seconds,
        "width": width,
        "height": height,
        "steps": flux_steps,
        "include_video_requested": include_video,
        "video_width": video_width,
        "video_height": video_height,
        "num_frames": num_frames,
        "video_steps": video_steps,
        "frame_rate": (
            video_generated["parameters"].get("frame_rate")
            if video_generated and isinstance(video_generated.get("parameters"), dict)
            else frame_rate
        ),
        "video_status": video_status,
        "motion_assets_loaded": motion_asset_load_names,
        "video_background_loaded": bool(generated.get("video_background_bytes")),
        "video_error": video_error,
        "video_parameters": video_generated.get("parameters") if video_generated else None,
        "video_animation_mode": (
            video_generated.get("parameters", {}).get("animation_mode")
            if video_generated
            else None
        ),
        "character_motion_sheet": (
            {
                "image_file_id": character_motion_sheet_asset.get("image_file_id"),
                "image_url": character_motion_sheet_asset.get("image_url"),
                "quality_tier": character_motion_sheet_asset.get("quality_tier"),
            }
            if character_motion_sheet_asset
            else None
        ),
        "secondary_motion_sheet": (
            {
                "image_file_id": secondary_motion_sheet_asset.get("image_file_id"),
                "image_url": secondary_motion_sheet_asset.get("image_url"),
                "quality_tier": secondary_motion_sheet_asset.get("quality_tier"),
            }
            if secondary_motion_sheet_asset
            else None
        ),
        "character_target_journey_sheet": (
            {
                "image_file_id": character_target_journey_sheet_asset.get(
                    "image_file_id"
                ),
                "image_url": character_target_journey_sheet_asset.get("image_url"),
                "quality_tier": character_target_journey_sheet_asset.get(
                    "quality_tier"
                ),
            }
            if character_target_journey_sheet_asset
            else None
        ),
        "character_run_cycle_sheet": (
            {
                "image_file_id": character_run_cycle_sheet_asset.get(
                    "image_file_id"
                ),
                "image_url": character_run_cycle_sheet_asset.get("image_url"),
                "quality_tier": character_run_cycle_sheet_asset.get(
                    "quality_tier"
                ),
            }
            if character_run_cycle_sheet_asset
            else None
        ),
        "character_crawl_cycle_sheet": (
            {
                "image_file_id": character_crawl_cycle_sheet_asset.get(
                    "image_file_id"
                ),
                "image_url": character_crawl_cycle_sheet_asset.get("image_url"),
                "quality_tier": character_crawl_cycle_sheet_asset.get(
                    "quality_tier"
                ),
            }
            if character_crawl_cycle_sheet_asset
            else None
        ),
        "character_climb_cycle_sheet": (
            {
                "image_file_id": character_climb_cycle_sheet_asset.get(
                    "image_file_id"
                ),
                "image_url": character_climb_cycle_sheet_asset.get("image_url"),
                "quality_tier": character_climb_cycle_sheet_asset.get(
                    "quality_tier"
                ),
            }
            if character_climb_cycle_sheet_asset
            else None
        ),
        "character_action_sheet": (
            {
                "image_file_id": character_action_sheet_asset.get("image_file_id"),
                "image_url": character_action_sheet_asset.get("image_url"),
                "quality_tier": character_action_sheet_asset.get("quality_tier"),
            }
            if character_action_sheet_asset
            else None
        ),
        "scene_partner_role": (secondary_story_cast_member or {}).get("role"),
        "scene_partner_name": (secondary_story_cast_member or {}).get("name"),
        "secondary_character_key": (
            (secondary_character_profile or {}).get("character_key")
        ),
        "secondary_selected_character_asset": (
            {
                "pose": secondary_character_asset.get("pose"),
                "emotion": secondary_character_asset.get("emotion"),
                "image_file_id": secondary_character_asset.get("image_file_id"),
                "image_url": secondary_character_asset.get("image_url"),
                "asset_version": secondary_character_asset.get("asset_version"),
                "asset_fingerprint": secondary_character_asset.get(
                    "asset_fingerprint"
                ),
            }
            if secondary_character_asset
            else None
        ),
        "video_motion_plan": (
            video_generated.get("parameters", {}).get("motion_plan")
            if video_generated
            else None
        ),
        "saved": scene_saved,
    }
    result = {
        "job_id": job_id,
        "prompt_id": job_id,
        "provider": generated["provider"],
        "image_file_id": image_file_id,
        "video_file_id": video_file_id,
        "image_url": image_url,
        "video_url": video_url,
        "elapsed_seconds": elapsed_seconds,
        "saved": scene_saved,
        "metadata": metadata,
    }
    return {
        "result": result,
        "metadata": metadata,
        "image_file_id": image_file_id,
        "image_url": image_url,
        "video_file_id": video_file_id,
        "video_url": video_url,
        "provider": generated["provider"],
        "scene_saved": scene_saved,
    }


async def execute_media_generation(
    *,
    story_text: str,
    story_id: Optional[str] = None,
    step_number: Optional[int] = None,
    genre: Optional[str] = None,
    age: Optional[str] = None,
    character_key: Optional[str] = None,
    scene_contract: Optional[Dict[str, Any]] = None,
    include_video: bool = False,
    width: int = 512,
    height: int = 512,
    flux_steps: int = 1,
    video_width: int = 960,
    video_height: int = 480,
    num_frames: int = 180,
    video_steps: int = 2,
    frame_rate: Optional[int] = None,
    owner_user_id: Optional[str] = None,
):
    media = await generate_and_store_backend_media(
        story_text=story_text,
        story_id=story_id,
        step_number=step_number,
        genre=genre,
        age=age,
        character_key=character_key,
        scene_contract=scene_contract,
        include_video=include_video,
        width=width,
        height=height,
        flux_steps=flux_steps,
        video_width=video_width,
        video_height=video_height,
        num_frames=num_frames,
        video_steps=video_steps,
        frame_rate=frame_rate,
        owner_user_id=owner_user_id,
    )
    result = media["result"]
    return {**result, "saved": media["scene_saved"]}


async def cached_media_files_exist(job, include_video):
    fields = ['image_file_id'] + (['video_file_id'] if include_video else [])
    for field in fields:
        file_id = coerce_object_id(job.get(field))
        if file_id is None:
            return False
        r2_record = await r2_media_index_collection.find_one({"_id": file_id})
        if r2_record:
            if not await r2_storage.exists(r2_record["key"]):
                return False
            continue
        files = await media_files_bucket.find({'_id': file_id}).to_list(length=1)
        if not files:
            return False
    return True


def build_active_media_job_key(
    owner_user_id: str,
    story_id: Optional[str],
    step_number: Optional[int],
) -> Optional[str]:
    if not story_id or step_number is None:
        return None
    return f"{owner_user_id}:{story_id}:{step_number}"


def build_media_job_cache_key(
    payload: MediaGenerationWithStorySchema,
    *,
    story_id: Optional[str],
    step_number: Optional[int],
) -> str:
    contract = (
        payload.scene_contract.model_dump(exclude_none=True)
        if payload.scene_contract
        else None
    )
    return build_media_cache_key(
        request={
            "media_backend": os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower(),
            "image_provider": (
                "nvidia-flux3-image-klein" if flux3_selected()
                else "nvidia-flux-1-schnell" if flux_selected()
                else "integrated" if os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated"
                else "local-or-huggingface"
            ),
            "video_provider": (
                "nvidia-cosmos3-nano" if payload.include_video and cosmos_selected()
                else "ltxv-t4" if payload.include_video and os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated"
                else "local-animation" if payload.include_video
                else None
            ),
            **(
                {"image_pipeline": "flux3-full-scene-prompt-v1"}
                if flux3_selected()
                else {"image_pipeline": "flux-schnell-background-character-composite-v1"}
                if flux_selected()
                else {"image_pipeline": "flux2-character-reference-v2"}
                if os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated"
                else {}
            ),
            **(
                {"video_pipeline": "cosmos3-nano-image-to-video-v1"}
                if payload.include_video and cosmos_selected()
                else {"video_pipeline": "ltxv-image-to-video-736-5s-v2"}
                if payload.include_video and os.getenv("STORY_MEDIA_BACKEND", "local").strip().lower() == "integrated"
                else {}
            ),
            "story_id": story_id,
            "step_number": step_number,
            "story_text": payload.story_text,
            "genre": payload.genre,
            "age": payload.age,
            "character_key": payload.character_key,
            "scene_contract": contract,
            "include_video": payload.include_video,
            "width": payload.width,
            "height": payload.height,
            "flux_steps": payload.flux_steps,
            "video_width": payload.video_width,
            "video_height": payload.video_height,
            "num_frames": payload.num_frames,
            "video_steps": payload.video_steps,
            "frame_rate": payload.frame_rate,
            "video_timeout": payload.video_timeout,
        }
    )


def media_job_request_matches(
    job: Dict[str, Any],
    payload: MediaGenerationWithStorySchema,
) -> bool:
    expected = payload.model_dump(exclude={"story_id", "step_number", "force_regenerate"})
    return all(
        _media_job_request_value(job, key) == value
        for key, value in expected.items()
    )


def build_media_job_document(
    payload: MediaGenerationWithStorySchema,
    *,
    story_id: Optional[str],
    step_number: Optional[int],
    owner_user_id: str,
) -> Dict[str, Any]:
    now = datetime.utcnow()
    request_payload = {
        "story_id": story_id,
        "step_number": step_number,
        "story_text": payload.story_text,
        "genre": payload.genre,
        "age": payload.age,
        "character_key": payload.character_key,
        "scene_contract": (
            payload.scene_contract.model_dump(exclude_none=True)
            if payload.scene_contract
            else None
        ),
        "include_video": payload.include_video,
        "width": payload.width,
        "height": payload.height,
        "flux_steps": payload.flux_steps,
        "video_width": payload.video_width,
        "video_height": payload.video_height,
        "num_frames": payload.num_frames,
        "video_steps": payload.video_steps,
        "frame_rate": payload.frame_rate,
        "video_timeout": payload.video_timeout,
    }
    cache_key = build_media_job_cache_key(
        payload,
        story_id=story_id,
        step_number=step_number,
    )
    job = {
        "story_id": ObjectId(story_id) if story_id else None,
        "owner_user_id": owner_user_id,
        "step_number": step_number,
        "story_text": payload.story_text,
        "genre": payload.genre,
        "age": payload.age,
        "character_key": payload.character_key,
        "scene_contract": (
            payload.scene_contract.model_dump(exclude_none=True)
            if payload.scene_contract
            else None
        ),
        "include_video": payload.include_video,
        "width": payload.width,
        "height": payload.height,
        "flux_steps": payload.flux_steps,
        "video_width": payload.video_width,
        "video_height": payload.video_height,
        "num_frames": payload.num_frames,
        "video_steps": payload.video_steps,
        "frame_rate": payload.frame_rate,
        "video_timeout": payload.video_timeout,
        "status": "pending",
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "completed_at": None,
        "worker_id": None,
        "error": None,
        "image_file_id": None,
        "video_file_id": None,
        "image_url": None,
        "video_url": None,
        "provider": None,
        "cache_key": cache_key,
        "request": request_payload,
        "result": None,
        "result_metadata": None,
        "scene_synced_at": None,
        "schema_version": 2,
    }
    active_key = build_active_media_job_key(owner_user_id, story_id, step_number)
    if active_key:
        job["active_key"] = active_key
    return job


async def enqueue_media_job(
    payload: MediaGenerationWithStorySchema,
    *,
    story_id: Optional[str],
    step_number: Optional[int],
    owner_user_id: str,
):
    lock = media_enqueue_locks.setdefault(owner_user_id, asyncio.Lock())
    async with lock:
        cache_key = build_media_job_cache_key(
            payload,
            story_id=story_id,
            step_number=step_number,
        )
        revision = await asyncio.to_thread(render_revision, Path(__file__).resolve().parent.parent)
        if payload.character_key:
            profile = await character_profiles_collection.find_one({'character_key': payload.character_key})
            revision += hashlib.sha256(json.dumps(profile, sort_keys=True, default=str).encode('utf-8')).hexdigest()
        cache_key = f"{cache_key}:{revision}"
        active_key = build_active_media_job_key(
            owner_user_id,
            story_id,
            step_number,
        )
        if active_key:
            existing_job = await media_jobs_collection.find_one(
                {
                    "active_key": active_key,
                    "status": {"$in": ["pending", "running"]},
                }
            )
            if existing_job:
                if not media_job_request_matches(existing_job, payload):
                    raise HTTPException(
                        status_code=409,
                        detail="A different media job is already active for this scene.",
                    )
                if story_id is not None and step_number is not None:
                    await persist_scene_media(
                        story_id=story_id,
                        step_number=step_number,
                        media_job_id=serialize_object_id(existing_job.get("_id")),
                        media_status=str(existing_job.get("status") or "pending"),
                    )
                return serialize_media_job_document(existing_job)

        if payload.force_regenerate and payload.include_video:
            cache_key = f"{cache_key}:regenerate:{secrets.token_hex(16)}"
            cached_job = None
        else:
            cached_job = await media_jobs_collection.find_one(
                {
                    "owner_user_id": owner_user_id,
                    "cache_key": cache_key,
                    "status": "completed",
                }
            )
        if cached_job and not await cached_media_files_exist(cached_job, payload.include_video):
            await media_jobs_collection.update_one(
                {'_id': cached_job['_id'], 'status': 'completed'},
                {'$unset': {'cache_key': ''}},
            )
            cached_job = None
        if cached_job:
            if story_id is not None and step_number is not None:
                await persist_scene_media(
                    story_id=story_id,
                    step_number=step_number,
                    media_job_id=serialize_object_id(cached_job.get("_id")),
                    media_status="completed",
                    image_url=cached_job.get("image_url"),
                    video_url=cached_job.get("video_url"),
                    image_file_id=serialize_object_id(cached_job.get("image_file_id")),
                    video_file_id=serialize_object_id(cached_job.get("video_file_id")),
                )
            return serialize_media_job_document(cached_job)

        active_count = await media_jobs_collection.count_documents(
            {
                "owner_user_id": owner_user_id,
                "status": {"$in": ["pending", "running"]},
            }
        )
        if active_count >= MEDIA_MAX_ACTIVE_JOBS_PER_USER:
            raise HTTPException(
                status_code=429,
                detail="Too many active media jobs. Wait for the current jobs to finish.",
            )

        job = build_media_job_document(
            payload,
            story_id=story_id,
            step_number=step_number,
            owner_user_id=owner_user_id,
        )
        job['cache_key'] = cache_key
        try:
            result = await media_jobs_collection.insert_one(job)
        except DuplicateKeyError:
            existing_job = await media_jobs_collection.find_one(
                {"active_key": active_key}
            )
            if existing_job:
                if not media_job_request_matches(existing_job, payload):
                    raise HTTPException(
                        status_code=409,
                        detail="A different media job is already active for this scene.",
                    )
                if story_id is not None and step_number is not None:
                    await persist_scene_media(
                        story_id=story_id,
                        step_number=step_number,
                        media_job_id=serialize_object_id(existing_job.get("_id")),
                        media_status=str(existing_job.get("status") or "pending"),
                    )
                return serialize_media_job_document(existing_job)
            raise HTTPException(status_code=409, detail="Media job is already active.")

        created_job = await media_jobs_collection.find_one({"_id": result.inserted_id})
        if not created_job:
            raise HTTPException(status_code=500, detail="Media job could not be created.")

        if story_id is not None and step_number is not None:
            job_id = serialize_object_id(result.inserted_id)
            scene_marked = await persist_scene_media(
                story_id=story_id,
                step_number=step_number,
                media_job_id=job_id,
                media_status="pending",
            )
            if not scene_marked:
                now = datetime.utcnow()
                await media_jobs_collection.update_one(
                    {"_id": result.inserted_id},
                    {
                        "$set": {
                            "status": "failed",
                            "updated_at": now,
                            "completed_at": now,
                            "error": "Story scene disappeared before media generation.",
                        },
                        "$unset": {"active_key": ""},
                    },
                )
                raise HTTPException(status_code=404, detail="Scene not found.")

        return serialize_media_job_document(created_job)


async def claim_pending_media_job() -> Optional[Dict[str, Any]]:
    now = datetime.utcnow()
    return await media_jobs_collection.find_one_and_update(
        {"status": "pending"},
        {
            "$set": {
                "status": "running",
                "worker_id": MEDIA_GENERATION_WORKER_ID,
                "started_at": now,
                "updated_at": now,
                "error": None,
            }
        },
        sort=[("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def reset_stale_running_media_jobs() -> int:
    cutoff = datetime.utcnow() - timedelta(seconds=MEDIA_JOB_STALE_SECONDS)
    result = await media_jobs_collection.update_many(
        {
            "status": "running",
            "$or": [
                {"updated_at": {"$lt": cutoff}},
                {
                    "updated_at": None,
                    "started_at": {"$lt": cutoff},
                },
            ],
        },
        {
            "$set": {
                "status": "pending",
                "updated_at": datetime.utcnow(),
                "error": "Requeued stale running media job.",
            },
            "$unset": {
                "worker_id": "",
                "started_at": "",
            },
        },
    )
    return result.modified_count


async def mark_media_job_failed(job: Dict[str, Any], error_message: str) -> None:
    now = datetime.utcnow()
    await media_jobs_collection.update_one(
        {
            "_id": job["_id"],
            "status": "running",
            "worker_id": MEDIA_GENERATION_WORKER_ID,
        },
        {
            "$set": {
                "status": "failed",
                "updated_at": now,
                "completed_at": now,
                "error": error_message,
            },
            "$unset": {"active_key": ""},
        },
    )


async def heartbeat_media_job(job: Dict[str, Any]) -> None:
    while True:
        await asyncio.sleep(MEDIA_JOB_HEARTBEAT_SECONDS)
        result = await media_jobs_collection.update_one(
            {
                "_id": job["_id"],
                "status": "running",
                "worker_id": MEDIA_GENERATION_WORKER_ID,
            },
            {"$set": {"updated_at": datetime.utcnow()}},
        )
        if result.matched_count == 0:
            return


async def complete_media_job_with_backend_provider(job: Dict[str, Any]) -> None:
    job_id = serialize_object_id(job["_id"])
    story_id = serialize_object_id(_media_job_request_value(job, "story_id"))
    step_number = _media_job_request_value(job, "step_number")
    include_video = bool(_media_job_request_value(job, "include_video", False))
    heartbeat_task = asyncio.create_task(heartbeat_media_job(job))
    try:
        generated = await generate_and_store_backend_media(
            story_text=str(_media_job_request_value(job, "story_text", "")),
            story_id=story_id,
            step_number=step_number,
            genre=_media_job_request_value(job, "genre"),
            age=_media_job_request_value(job, "age"),
            character_key=_media_job_request_value(job, "character_key"),
            scene_contract=_media_job_request_value(job, "scene_contract"),
            include_video=include_video,
            width=int(_media_job_request_value(job, "width", 512)),
            height=int(_media_job_request_value(job, "height", 512)),
            flux_steps=int(_media_job_request_value(job, "flux_steps", 1)),
            video_width=int(_media_job_request_value(job, "video_width", 960)),
            video_height=int(_media_job_request_value(job, "video_height", 480)),
            num_frames=int(_media_job_request_value(job, "num_frames", 180)),
            video_steps=int(_media_job_request_value(job, "video_steps", 2)),
            frame_rate=(
                int(_media_job_request_value(job, "frame_rate"))
                if _media_job_request_value(job, "frame_rate") is not None
                else None
            ),
            seed=_media_job_request_value(job, "seed"),
            job_id=job_id,
            owner_user_id=str(job.get("owner_user_id") or "") or None,
        )
    finally:
        heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat_task

    now = datetime.utcnow()
    image_object_id = coerce_object_id(generated["image_file_id"])
    video_object_id = coerce_object_id(generated["video_file_id"])
    video_failed = include_video and not generated.get("video_url")
    final_status = "partial" if video_failed else "completed"
    video_error = (generated.get("metadata") or {}).get("video_error")
    result = await media_jobs_collection.update_one(
        {
            "_id": job["_id"],
            "status": "running",
            "worker_id": MEDIA_GENERATION_WORKER_ID,
        },
        {
            "$set": {
                "status": final_status,
                "updated_at": now,
                "completed_at": now,
                "error": video_error if video_failed else None,
                "image_file_id": image_object_id or generated["image_file_id"],
                "video_file_id": video_object_id or generated["video_file_id"],
                "image_url": generated["image_url"],
                "video_url": generated["video_url"],
                "provider": generated["provider"],
                "result_metadata": generated["metadata"],
                "result": generated["result"],
                "scene_synced_at": now if generated["scene_saved"] or story_id is None else None,
            },
            "$unset": {"active_key": ""},
        },
    )
    if result.matched_count == 0:
        logger.warning("Media job %s lost its worker lease before completion.", job_id)


async def media_generation_worker_loop() -> None:
    last_stale_check = 0.0
    while True:
        try:
            now = time.monotonic()
            if now - last_stale_check >= 60:
                reset_count = await reset_stale_running_media_jobs()
                if reset_count:
                    logger.info("Requeued %s stale media jobs.", reset_count)
                last_stale_check = now

            job = await claim_pending_media_job()
            if job is None:
                await asyncio.sleep(MEDIA_GENERATION_WORKER_INTERVAL_SECONDS)
                continue

            try:
                await complete_media_job_with_backend_provider(job)
            except (HfMediaError, Exception) as exc:
                logger.exception("Media job %s failed.", job.get("_id"))
                await mark_media_job_failed(job, str(exc))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Media generation worker loop failed.")
            await asyncio.sleep(MEDIA_GENERATION_WORKER_INTERVAL_SECONDS)


def story_is_completed(story: Dict[str, Any]) -> bool:
    return bool(
        story.get("completed")
        or story.get("status") == "completed"
        or story.get("generation_status") == "completed"
    )


def scene_image_file_id(scene: Dict[str, Any]) -> str:
    value = str(scene.get("image_file_id") or "").strip()
    if ObjectId.is_valid(value):
        return value
    match = re.search(
        r"/api/media/(?:images|files)/([0-9a-fA-F]{24})",
        str(scene.get("image_url") or ""),
    )
    return match.group(1) if match else ""


async def enqueue_story_journey_video(
    story_id: str,
    *,
    manual_retry: bool = False,
) -> Dict[str, Any]:
    """Persist a durable montage job on the owning story document."""
    if not ObjectId.is_valid(story_id):
        return {"status": "unavailable", "error": "Invalid story ID."}
    story = await stories_collection.find_one({"_id": ObjectId(story_id)})
    if not story or not story_is_completed(story):
        return {"status": "not_completed"}

    scenes = sorted(story.get("scenes") or [], key=lambda item: item.get("step_number", 0))
    image_ids = [scene_image_file_id(scene) for scene in scenes]
    missing = not scenes or any(not file_id for file_id in image_ids)
    now = datetime.utcnow()
    current_status = str(story.get("assembled_video_status") or "")
    if missing:
        if current_status not in {"completed", "running"}:
            waiting_fields = {
                "assembled_video_status": "waiting_for_images",
                "assembled_video_error": None,
                "assembled_video_updated_at": now,
            }
            if manual_retry or current_status in {"failed", "waiting_for_images"}:
                waiting_fields["assembled_video_attempts"] = 0
            await stories_collection.update_one(
                {"_id": story["_id"], "assembled_video_status": {"$ne": "running"}},
                {"$set": waiting_fields},
            )
        return {"status": current_status if current_status in {"completed", "running"} else "waiting_for_images"}
    if len(scenes) > 20:
        message = "동화 삽화가 너무 많아 한 편의 영상으로 만들 수 없어요."
        await stories_collection.update_one(
            {"_id": story["_id"]},
            {"$set": {
                "assembled_video_status": "failed",
                "assembled_video_error": message,
                "assembled_video_updated_at": now,
            }},
        )
        return {"status": "failed", "error": message}

    fingerprint = hashlib.sha256(
        ("illustration-dissolve-v1|" + "|".join(
            f"{scene.get('step_number', index + 1)}:{file_id}"
            for index, (scene, file_id) in enumerate(zip(scenes, image_ids))
        )).encode("utf-8")
    ).hexdigest()
    if current_status == "completed" and story.get("assembled_video_fingerprint") == fingerprint:
        return {"status": "completed", "video_url": story.get("assembled_video_url")}
    if current_status in {"pending", "running"} and story.get("assembled_video_fingerprint") == fingerprint:
        return {"status": current_status, "video_url": story.get("assembled_video_url")}
    if (
        current_status == "failed"
        and story.get("assembled_video_fingerprint") == fingerprint
        and int(story.get("assembled_video_attempts") or 0) >= JOURNEY_VIDEO_MAX_ATTEMPTS
        and not manual_retry
    ):
        return {"status": "failed", "error": story.get("assembled_video_error")}

    fields: Dict[str, Any] = {
        "assembled_video_status": "pending",
        "assembled_video_fingerprint": fingerprint,
        "assembled_video_error": None,
        "assembled_video_next_retry_at": now,
        "assembled_video_updated_at": now,
    }
    if (
        manual_retry
        or current_status == "waiting_for_images"
        or story.get("assembled_video_fingerprint") != fingerprint
    ):
        fields["assembled_video_attempts"] = 0
    result = await stories_collection.update_one(
        {
            "_id": story["_id"],
            "assembled_video_status": {"$ne": "running"},
        },
        {"$set": fields, "$unset": {"assembled_video_started_at": ""}},
    )
    if not result.matched_count:
        latest = await stories_collection.find_one({"_id": story["_id"]})
        return {"status": (latest or {}).get("assembled_video_status", "pending")}
    return {"status": "pending", "fingerprint": fingerprint}


async def load_story_media_owner_context(story_owner_id: str) -> tuple:
    allowed_owner_ids = {str(story_owner_id or "").strip()}
    user = None
    if ObjectId.is_valid(story_owner_id):
        user = await users_collection.find_one({"_id": ObjectId(story_owner_id)})
    else:
        user = await users_collection.find_one({"$or": [
            {"id": story_owner_id},
            {"social_id": story_owner_id},
            {"kakao_id": story_owner_id},
            {"account_id": story_owner_id},
        ]})
    if user:
        allowed_owner_ids.update(str(value) for value in story_owner_ids(user))
        canonical_owner_id = str(user["_id"])
    else:
        canonical_owner_id = str(story_owner_id or "")
    allowed_owner_ids.discard("")
    return allowed_owner_ids, canonical_owner_id


async def load_story_image_bytes(
    story_id: str,
    allowed_owner_ids: set,
    scene: Dict[str, Any],
) -> bytes:
    file_id = scene_image_file_id(scene)
    object_id = coerce_object_id(file_id)
    if object_id is None:
        raise ValueError("Scene illustration has no stored media ID")

    r2_record = await r2_media_index_collection.find_one({"_id": object_id})
    if r2_record:
        metadata = r2_record.get("metadata") or {}
        linked_story_id = str(metadata.get("story_id") or "")
        linked_owner_id = str(metadata.get("owner_user_id") or "")
        if linked_story_id and linked_story_id != story_id:
            raise ValueError("Illustration is linked to a different story")
        if linked_owner_id and linked_owner_id not in allowed_owner_ids:
            raise ValueError("Illustration belongs to a different user")
        size = int(r2_record.get("size", -1))
        if size <= 0 or size > JOURNEY_VIDEO_MAX_IMAGE_BYTES:
            raise ValueError("Illustration exceeds the montage size limit")
        content = await r2_storage.get(r2_record["key"], JOURNEY_VIDEO_MAX_IMAGE_BYTES)
        if len(content) != size or hashlib.sha256(content).hexdigest() != r2_record.get("sha256"):
            raise ValueError("Illustration integrity check failed")
        return content

    if scene.get("image_storage") == "r2" and r2_storage.enabled():
        content = await r2_storage.get(
            r2_storage.object_key(story_id, "image", file_id),
            JOURNEY_VIDEO_MAX_IMAGE_BYTES,
        )
        if not content:
            raise ValueError("Stored illustration is empty")
        return content

    grid_out = await media_files_bucket.open_download_stream(object_id)
    try:
        metadata = getattr(grid_out, "metadata", None) or {}
        linked_story_id = str(metadata.get("story_id") or "")
        linked_owner_id = str(metadata.get("owner_user_id") or "")
        if linked_story_id and linked_story_id != story_id:
            raise ValueError("Illustration is linked to a different story")
        if linked_owner_id and linked_owner_id not in allowed_owner_ids:
            raise ValueError("Illustration belongs to a different user")
        if int(getattr(grid_out, "length", 0)) > JOURNEY_VIDEO_MAX_IMAGE_BYTES:
            raise ValueError("Illustration exceeds the montage size limit")
        content = await grid_out.read(JOURNEY_VIDEO_MAX_IMAGE_BYTES + 1)
        if not content or len(content) > JOURNEY_VIDEO_MAX_IMAGE_BYTES:
            raise ValueError("Invalid stored illustration size")
        return content
    finally:
        close = getattr(grid_out, "close", None)
        if callable(close):
            close()


async def remove_stored_media(file_id: str) -> None:
    object_id = coerce_object_id(file_id)
    if object_id is None:
        return
    record = await r2_media_index_collection.find_one({"_id": object_id})
    if record:
        await r2_storage.delete(record["key"])
        await r2_media_index_collection.delete_one({"_id": object_id})
        return
    try:
        await media_files_bucket.delete(object_id)
    except NoFile:
        pass


async def claim_journey_video_job() -> Optional[Dict[str, Any]]:
    now = datetime.utcnow()
    return await stories_collection.find_one_and_update(
        {
            "assembled_video_status": "pending",
            "assembled_video_attempts": {"$lt": JOURNEY_VIDEO_MAX_ATTEMPTS},
            "$or": [
                {"assembled_video_next_retry_at": {"$exists": False}},
                {"assembled_video_next_retry_at": {"$lte": now}},
            ],
        },
        {
            "$set": {
                "assembled_video_status": "running",
                "assembled_video_started_at": now,
                "assembled_video_updated_at": now,
                "assembled_video_error": None,
            },
            "$inc": {"assembled_video_attempts": 1},
        },
        sort=[("assembled_video_next_retry_at", 1), ("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def run_journey_video_job(story: Dict[str, Any]) -> None:
    story_id = str(story["_id"])
    fingerprint = str(story.get("assembled_video_fingerprint") or "")
    previous_video_file_id = str(story.get("assembled_video_file_id") or "")
    previous_video_storage = str(story.get("assembled_video_storage") or "")
    scenes = sorted(story.get("scenes") or [], key=lambda item: item.get("step_number", 0))
    story_owner_id = str(story.get("user_id") or "")
    allowed_owner_ids = {story_owner_id}
    owner_id = story_owner_id
    images = []
    try:
        allowed_owner_ids, owner_id = await load_story_media_owner_context(story_owner_id)
        total_image_bytes = 0
        for scene in scenes:
            image = await load_story_image_bytes(story_id, allowed_owner_ids, scene)
            total_image_bytes += len(image)
            if total_image_bytes > JOURNEY_VIDEO_MAX_TOTAL_IMAGE_BYTES:
                raise ValueError("Story illustrations exceed the video server input limit")
            images.append(image)
        provider_status = integrated_media_configuration()
        if not provider_status.get("configured"):
            raise RuntimeError(provider_status.get("configuration_error") or "통합 영상 서버 주소가 설정되지 않았어요.")
        base_url = (
            (os.getenv("AI_API_BASE_URL") or os.getenv("STORY_API_BASE_URL") or "")
            .strip()
            .rstrip("/")
        )
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(330, connect=15),
            follow_redirects=False,
        ) as client:
            response = await client.post(
                f"{base_url}/story/video/assemble",
                json={"images_b64": [base64.b64encode(image).decode("ascii") for image in images]},
            )
            response.raise_for_status()
        payload = response.json()
        if payload.get("content_type") != "video/mp4":
            raise ValueError("Integrated video server returned an unexpected content type")
        encoded_video = payload.get("video_b64")
        if not isinstance(encoded_video, str) or not encoded_video or len(encoded_video) > 40_000_000:
            raise ValueError("Integrated video server returned an invalid video payload")
        video = base64.b64decode(encoded_video, validate=True)
        if len(video) < 12 or len(video) > JOURNEY_VIDEO_MAX_OUTPUT_BYTES or video[4:8] != b"ftyp":
            raise ValueError("Integrated video server returned an invalid or oversized MP4")

        saved = await upload_generated_media_file(
            content=video,
            content_type="video/mp4",
            media_kind="video",
            story_id=story_id,
            owner_user_id=owner_id,
            provider=str(payload.get("provider") or "integrated-story-assembly"),
            model=str(payload.get("model") or "imageio+ffmpeg"),
            extra_metadata={"assembled_story_video": True, "fingerprint": fingerprint},
        )
        file_id = saved["file_id"]
        url = f"/api/stories/{story_id}/journey-video?v={file_id}"
        result = await stories_collection.update_one(
            {
                "_id": story["_id"],
                "assembled_video_status": "running",
                "assembled_video_fingerprint": fingerprint,
            },
            {
                "$set": {
                    "assembled_video_file_id": file_id,
                    "assembled_video_url": url,
                    "assembled_video_storage": "indexed",
                    "assembled_video_status": "completed",
                    "assembled_video_error": None,
                    "assembled_video_completed_at": datetime.utcnow(),
                    "assembled_video_updated_at": datetime.utcnow(),
                },
                "$unset": {"assembled_video_started_at": "", "assembled_video_next_retry_at": ""},
            },
        )
        if not result.matched_count:
            await remove_stored_media(file_id)
            logger.info("Discarded stale assembled video for story %s", story_id)
        elif (
            previous_video_file_id
            and previous_video_file_id != file_id
            and previous_video_storage in {"indexed", "gridfs"}
        ):
            try:
                await remove_stored_media(previous_video_file_id)
            except Exception:
                logger.exception("Could not remove replaced assembled video for story %s", story_id)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        attempts = int(story.get("assembled_video_attempts") or 1)
        retry = attempts < JOURNEY_VIDEO_MAX_ATTEMPTS
        delay_seconds = min(120, 15 * (2 ** max(0, attempts - 1)))
        message = "영상 합성에 실패했어요. 자동으로 다시 시도하고 있어요." if retry else "영상 합성에 실패했어요. 서재에서 다시 시도해 주세요."
        logger.exception("Journey video job failed for story %s (%s)", story_id, type(error).__name__)
        await stories_collection.update_one(
            {
                "_id": story["_id"],
                "assembled_video_status": "running",
                "assembled_video_fingerprint": fingerprint,
            },
            {
                "$set": {
                    "assembled_video_status": "pending" if retry else "failed",
                    "assembled_video_error": message,
                    "assembled_video_next_retry_at": datetime.utcnow() + timedelta(seconds=delay_seconds) if retry else None,
                    "assembled_video_updated_at": datetime.utcnow(),
                },
                "$unset": {"assembled_video_started_at": ""},
            },
        )


async def journey_video_worker_loop() -> None:
    last_stale_check = 0.0
    while True:
        try:
            now_tick = time.monotonic()
            if now_tick - last_stale_check >= 60:
                stale_before = datetime.utcnow() - timedelta(seconds=JOURNEY_VIDEO_STALE_SECONDS)
                await stories_collection.update_many(
                    {
                        "assembled_video_status": "running",
                        "assembled_video_started_at": {"$lt": stale_before},
                        "assembled_video_attempts": {"$lt": JOURNEY_VIDEO_MAX_ATTEMPTS},
                    },
                    {"$set": {
                        "assembled_video_status": "pending",
                        "assembled_video_next_retry_at": datetime.utcnow(),
                        "assembled_video_error": "서버가 재시작되어 영상을 다시 만들고 있어요.",
                        "assembled_video_updated_at": datetime.utcnow(),
                    }, "$unset": {"assembled_video_started_at": ""}},
                )
                await stories_collection.update_many(
                    {
                        "assembled_video_status": "running",
                        "assembled_video_started_at": {"$lt": stale_before},
                        "assembled_video_attempts": {"$gte": JOURNEY_VIDEO_MAX_ATTEMPTS},
                    },
                    {"$set": {
                        "assembled_video_status": "failed",
                        "assembled_video_error": "영상 합성이 중단됐어요. 서재에서 다시 시도해 주세요.",
                        "assembled_video_updated_at": datetime.utcnow(),
                    }, "$unset": {"assembled_video_started_at": ""}},
                )
                last_stale_check = now_tick

            job = await claim_journey_video_job()
            if job is None:
                await asyncio.sleep(JOURNEY_VIDEO_WORKER_INTERVAL_SECONDS)
                continue
            await run_journey_video_job(job)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Journey video worker loop failed")
            await asyncio.sleep(JOURNEY_VIDEO_WORKER_INTERVAL_SECONDS)


async def sync_story_scene_for_job(job: Dict[str, Any]) -> Dict[str, Any]:
    if job.get("status") not in {"completed", "partial"}:
        return job

    media_result = extract_media_result(job) or {}
    image_url = media_result.get("image_url")
    video_url = media_result.get("video_url")
    image_file_id = media_result.get("image_file_id")
    video_file_id = media_result.get("video_file_id")
    update_fields: Dict[str, Any] = {}

    if image_url and job.get("image_url") != image_url:
        update_fields["image_url"] = image_url
    if video_url and job.get("video_url") != video_url:
        update_fields["video_url"] = video_url
    if image_file_id and serialize_object_id(job.get("image_file_id")) != image_file_id:
        update_fields["image_file_id"] = ObjectId(image_file_id)
    if video_file_id and serialize_object_id(job.get("video_file_id")) != video_file_id:
        update_fields["video_file_id"] = ObjectId(video_file_id)

    story_id = serialize_object_id(job.get("story_id"))
    if not story_id and not job.get("scene_synced_at"):
        update_fields["scene_synced_at"] = datetime.utcnow()
    elif (
        story_id
        and job.get("step_number") is not None
        and not job.get("scene_synced_at")
        and (image_url or video_url)
    ):
        scene_saved = await persist_scene_media(
            story_id=story_id,
            step_number=job["step_number"],
            scene_contract=(job.get("result_metadata") or {}).get("scene_contract"),
            image_url=image_url,
            video_url=video_url,
            image_file_id=image_file_id,
            video_file_id=video_file_id,
            media_job_id=serialize_object_id(job.get("_id")),
            media_status=str(job.get("status") or "completed"),
            media_error=job.get("error"),
            expected_media_job_id=serialize_object_id(job.get("_id")),
        )
        update_fields["scene_synced_at"] = datetime.utcnow()
        if not scene_saved:
            update_fields["scene_sync_status"] = "skipped_superseded"

    if not update_fields:
        return job

    update_fields["updated_at"] = datetime.utcnow()
    await media_jobs_collection.update_one(
        {"_id": job["_id"]},
        {"$set": update_fields},
    )
    return {**job, **update_fields}


async def load_media_job(job_id: str, *, sync_scene: bool = True) -> Dict[str, Any]:
    job = await media_jobs_collection.find_one({"_id": require_object_id(job_id, "job_id")})
    if not job:
        raise HTTPException(status_code=404, detail="Media job not found.")
    if sync_scene:
        job = await sync_story_scene_for_job(job)
    return job


async def sync_completed_media_jobs_batch(limit: int = 20) -> None:
    cursor = media_jobs_collection.find(
        {
            "status": {"$in": ["completed", "partial"]},
            "$or": [
                {"scene_synced_at": None},
                {"scene_synced_at": {"$exists": False}},
            ],
        }
    ).sort("completed_at", 1).limit(limit)

    async for job in cursor:
        try:
            await sync_story_scene_for_job(job)
        except Exception:
            logger.exception("Failed to sync completed media job %s", job.get("_id"))


async def media_job_sync_loop() -> None:
    while True:
        try:
            await sync_completed_media_jobs_batch()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Media job sync loop failed.")
        await asyncio.sleep(MEDIA_JOB_SYNC_INTERVAL_SECONDS)


@app.on_event("startup")
async def startup_event():
    global media_job_sync_task, media_generation_worker_task, journey_video_worker_task
    await init_database()
    provider_status = media_provider_readiness()
    if not provider_status["configured"]:
        logger.error(
            "Media image generation is not configured: %s",
            provider_status["configuration_error"],
        )
    try:
        seeded_characters = await seed_default_character_profiles()
        logger.info("Seeded %s default character profiles.", seeded_characters)
    except Exception:
        logger.exception("Default character profile seeding failed.")
    try:
        visual_sync = await sync_visual_vocabulary()
        logger.info("Visual vocabulary sync completed: %s", visual_sync)
    except Exception:
        logger.exception("Visual vocabulary sync failed; base media selection remains active.")
    if media_job_sync_task is None or media_job_sync_task.done():
        media_job_sync_task = asyncio.create_task(media_job_sync_loop())
    if media_generation_worker_task is None or media_generation_worker_task.done():
        media_generation_worker_task = asyncio.create_task(media_generation_worker_loop())
    if journey_video_worker_task is None or journey_video_worker_task.done():
        journey_video_worker_task = asyncio.create_task(journey_video_worker_loop())


@app.on_event("shutdown")
async def shutdown_event():
    global media_job_sync_task, media_generation_worker_task, journey_video_worker_task
    tasks = [
        media_job_sync_task,
        media_generation_worker_task,
        journey_video_worker_task,
        *list(notice_email_tasks),
    ]
    for task in tasks:
        if task is None:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    media_job_sync_task = None
    media_generation_worker_task = None
    journey_video_worker_task = None
    notice_email_tasks.clear()


async def require_admin(account_id: Optional[str]):
    if not is_admin_account_id(account_id):
        raise HTTPException(status_code=403, detail="愿由ъ옄 沅뚰븳???꾩슂?⑸땲??")

    admin = await users_collection.find_one({"account_id": ADMIN_ACCOUNT_ID})
    if not admin:
        raise HTTPException(status_code=404, detail="愿由ъ옄 怨꾩젙??李얠쓣 ???놁뒿?덈떎.")


async def soft_delete_user_account(
    user: Dict[str, Any],
    *,
    reason: Optional[str],
    deleted_by: str,
) -> Dict[str, Any]:
    user_id = str(user["_id"])
    old_account_id = user.get("account_id")
    now = datetime.utcnow()
    anonymized_fields = build_soft_delete_fields(
        user_id,
        reason=reason,
        deleted_by=deleted_by,
        now=now,
    )

    story_result = await stories_collection.update_many(
        {"user_id": user_id_filter(user_id)},
        {
            "$set": {
                "author_nickname": DELETED_NICKNAME,
                "owner_deleted": True,
                "owner_deleted_at": now,
                "updated_at": now,
            }
        },
    )
    vocabulary_result = await vocabularies_collection.delete_many(
        {"user_id": user_id_filter(user_id)}
    )
    await voice_samples_collection.delete_many({"owner_id": user["_id"]})

    anonymized_posts = 0
    anonymized_comment_threads = 0
    if old_account_id:
        post_result = await community_posts_collection.update_many(
            {"author_account_id": old_account_id},
            {
                "$set": {
                    "author_name": DELETED_NICKNAME,
                    "author_account_id": None,
                    "author_deleted": True,
                    "author_deleted_at": now,
                }
            },
        )
        anonymized_posts = post_result.modified_count
        comment_result = await community_posts_collection.update_many(
            {"comments.author_account_id": old_account_id},
            {
                "$set": {
                    "comments.$[comment].author_name": DELETED_NICKNAME,
                    "comments.$[comment].author_account_id": None,
                    "comments.$[comment].author_deleted": True,
                }
            },
            array_filters=[{"comment.author_account_id": old_account_id}],
        )
        anonymized_comment_threads = comment_result.modified_count
        await community_posts_collection.update_many(
            {"liked_by": old_account_id},
            {
                "$pull": {"liked_by": old_account_id},
                "$inc": {"like_count": -1, "likes": -1},
            },
        )
        await reports_collection.update_many(
            {"reporter_account_id": old_account_id},
            {
                "$set": {
                    "reporter_account_id": None,
                    "reporter_deleted": True,
                }
            },
        )

    await users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": anonymized_fields, "$unset": {"voice_sample": "", "voice_sample_name": "", "selected_voice_sample_id": ""}},
    )
    return {
        "user_id": user_id,
        "status": "deleted",
        "anonymized_stories": story_result.modified_count,
        "deleted_vocabularies": vocabulary_result.deleted_count,
        "anonymized_posts": anonymized_posts,
        "anonymized_comment_threads": anonymized_comment_threads,
        "deleted_at": now,
    }


def serialize_admin_user(user: dict, story_count: int = 0, vocab_count: int = 0):
    return {
        "id": str(user["_id"]),
        "account_id": user.get("account_id"),
        "nickname": user.get("nickname", "?대쫫 ?놁쓬"),
        "email": user.get("email"),
        "phone": user.get("phone"),
        "address": user.get("address"),
        "provider": user.get("provider", "local"),
        "personality_type": user.get("personality_type", "Unknown"),
        "created_at": serialize_optional_datetime(user.get("created_at")),
        "last_login": serialize_optional_datetime(user.get("last_login")),
        "story_count": story_count,
        "vocab_count": vocab_count,
        "account_status": user.get("account_status", "active"),
        "warning_count": int(user.get("warning_count", 0) or 0),
        "report_count": int(user.get("report_count", 0) or 0),
        "deleted_at": serialize_optional_datetime(user.get("deleted_at")),
    }


def serialize_admin_story(story: dict):
    scenes = story.get("scenes", [])
    comments = story.get("comments", [])
    return {
        "id": str(story["_id"]),
        "user_id": str(story.get("user_id", "")),
        "author_nickname": story.get("author_nickname", "?숉솕 移쒓뎄"),
        "title": story.get("title", "?쒕ぉ ?녿뒗 ?숉솕"),
        "genre": story.get("genre", "?숉솕"),
        "target_age": story.get("target_age") or story.get("age", ""),
        "scene_count": len(scenes),
        "is_shared": bool(story.get("is_shared", False)),
        "likes": int(story.get("likes", 0) or 0),
        "comment_count": len(comments),
        "created_at": serialize_optional_datetime(story.get("created_at")),
        "updated_at": serialize_optional_datetime(story.get("updated_at")),
    }


def serialize_admin_post(post: dict):
    serialized = serialize_post(post)
    serialized["is_hidden"] = bool(post.get("is_hidden", False))
    serialized["moderation_status"] = post.get("moderation_status", "visible")
    serialized["report_count"] = int(post.get("report_count", 0) or 0)
    return serialized


def serialize_notice(notice: dict, *, include_delivery_error: bool = False) -> Dict[str, Any]:
    result = {
        "id": serialize_object_id(notice.get("_id")),
        "title": notice.get("title", "공지사항"),
        "content": notice.get("content", ""),
        "is_pinned": bool(notice.get("is_pinned", False)),
        "is_published": bool(notice.get("is_published", True)),
        "author_account_id": notice.get("author_account_id"),
        "created_at": serialize_optional_datetime(notice.get("created_at")),
        "published_at": serialize_optional_datetime(notice.get("published_at")),
        "updated_at": serialize_optional_datetime(notice.get("updated_at")),
        "email_requested": bool(notice.get("email_requested", False)),
        "email_delivery_status": notice.get("email_delivery_status", "not_requested"),
        "email_recipient_count": int(notice.get("email_recipient_count", 0) or 0),
        "email_sent_count": int(notice.get("email_sent_count", 0) or 0),
        "email_failed_count": int(notice.get("email_failed_count", 0) or 0),
    }
    if include_delivery_error:
        result["email_delivery_error"] = notice.get("email_delivery_error")
        result["target"] = notice.get("target", "all")
        result["target_user_ids"] = notice.get("target_user_ids", [])
    return result


async def deliver_notice_emails(notice_id: ObjectId) -> None:
    notice = await notices_collection.find_one({"_id": notice_id})
    if not notice:
        return
    if not smtp_is_configured():
        await notices_collection.update_one(
            {"_id": notice_id},
            {
                "$set": {
                    "email_delivery_status": "failed",
                    "email_delivery_error": "SMTP_HOST와 SMTP_FROM_EMAIL 설정이 필요합니다.",
                    "updated_at": datetime.utcnow(),
                }
            },
        )
        return

    recipient_filter = {
            "account_status": {"$ne": "deleted"},
            "email": {"$type": "string", "$ne": ""},
        }
    if notice.get("target", "all") == "users":
        recipient_filter["account_id"] = {"$in": notice.get("target_user_ids") or []}
    recipients = await users_collection.find(
        recipient_filter,
        {"email": 1},
    ).to_list(length=5000)
    recipient_emails = sorted(
        {
            normalized
            for user in recipients
            for normalized in [safe_normalize_email(user.get("email"))]
            if normalized
        }
    )
    await notices_collection.update_one(
        {"_id": notice_id},
        {
            "$set": {
                "email_delivery_status": "sending",
                "email_recipient_count": len(recipient_emails),
                "email_sent_count": 0,
                "email_failed_count": 0,
                "email_delivery_error": None,
                "updated_at": datetime.utcnow(),
            }
        },
    )

    sent_count = 0
    failed_count = 0
    errors = []
    title = str(notice.get("title") or "공지사항")
    subject = f"[동화 AI] {title}"
    body = str(notice.get("content", "")).strip()
    html_body = render_notice_email_html(title, body)
    for recipient in recipient_emails:
        try:
            await asyncio.to_thread(
                send_smtp_message,
                recipient=recipient,
                subject=subject,
                body=body,
                html_body=html_body,
            )
            sent_count += 1
        except Exception as exc:
            failed_count += 1
            if len(errors) < 3:
                errors.append(str(exc)[:240])
        await notices_collection.update_one(
            {"_id": notice_id},
            {
                "$set": {
                    "email_sent_count": sent_count,
                    "email_failed_count": failed_count,
                    "updated_at": datetime.utcnow(),
                }
            },
        )

    status = "completed" if failed_count == 0 else "completed_with_failures"
    await notices_collection.update_one(
        {"_id": notice_id},
        {
            "$set": {
                "email_delivery_status": status,
                "email_delivery_error": "; ".join(errors) if errors else None,
                "updated_at": datetime.utcnow(),
            }
        },
    )


def schedule_notice_email_delivery(notice_id: ObjectId) -> None:
    task = asyncio.create_task(deliver_notice_emails(notice_id))
    notice_email_tasks.add(task)
    task.add_done_callback(notice_email_tasks.discard)


def _character_emoji(role: str) -> str:
    return {
        "hero": "🧭",
        "target": "🌟",
        "antagonist": "🛡️",
        "companion": "🪽",
        "guide": "🌲",
    }.get(role, "✨")


def _character_personality(member: Dict[str, Any]) -> str:
    description = str(
        member.get("fixed_description")
        or member.get("source_description")
        or "따뜻하고 용감한 마음"
    ).strip()
    return " ".join(description.split())[:180]


def _serialize_story_character(member: Dict[str, Any]) -> Dict[str, str]:
    role = str(member.get("role") or "companion").strip().lower()
    name = str(member.get("name") or member.get("profile_name") or "이야기 속 친구").strip()
    return {
        "name": name[:80],
        "role": role[:40],
        "personality": _character_personality(member),
        "greeting": f"안녕! 나는 {name}야. 우리 모험에서 궁금한 점을 물어봐.",
        "avatar_emoji": _character_emoji(role),
    }


def _parse_legacy_story_characters(story_text: str) -> list[Dict[str, Any]]:
    match = re.search(
        r"\[(?:등장인물|CHARACTERS)\]\s*(\{.*?\})",
        story_text or "",
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return []
    try:
        parsed = ast.literal_eval(match.group(1))
    except (SyntaxError, ValueError):
        return []
    if not isinstance(parsed, dict):
        return []
    return [
        {
            "role": str(role),
            "name": extract_character_name(str(description)),
            "source_description": str(description),
        }
        for role, description in parsed.items()
        if str(role).strip() not in {"key_item", "item", "location"}
    ][:5]


async def resolve_chat_characters(payload: StoryCharacterDiscoverySchema) -> list[Dict[str, Any]]:
    cast = await load_story_cast(payload.story_id)
    if cast:
        return [_serialize_story_character(member) for member in cast[:5]]
    return [
        _serialize_story_character(member)
        for member in _parse_legacy_story_characters(payload.story_text)
    ]


def _character_chat_reply(character: Dict[str, Any], message: str) -> Dict[str, Any]:
    name = str(character.get("name") or "이야기 속 친구")
    personality = str(character.get("personality") or "따뜻하고 용감한 마음")
    normalized = " ".join(message.split())
    if re.search(r"기분|마음|무서|두려", normalized):
        reply = (
            f"솔직히 조금 떨렸지만, {personality[:70]} 마음을 잃지 않으려고 했어. "
            "친구들과 함께라서 끝까지 용기를 낼 수 있었지."
        )
    elif re.search(r"왜|이유|어째서", normalized):
        reply = (
            f"나는 {name}에게 소중한 것을 지키는 일이 가장 중요하다고 생각했어. "
            "그래서 서두르지 않고 친구들의 이야기를 들은 다음 움직였지."
        )
    elif re.search(r"친구|좋아|고마", normalized):
        reply = "그렇게 물어봐 줘서 정말 고마워! 우리 모험에서 친구의 마음은 가장 큰 힘이었어."
    else:
        reply = (
            f"재미있는 질문이야. 나는 {personality[:90]} 성격으로 그 순간을 지나왔어. "
            "너라면 우리 이야기에서 어떤 선택을 했을지 궁금해!"
        )
    return {
        "reply": reply,
        "suggested_replies": [
            "다시 모험한다면 무엇을 하고 싶어?",
            "가장 고마웠던 친구는 누구야?",
            "나도 용기를 내려면 어떻게 해야 해?",
        ],
    }


@app.post("/story/characters")
async def discover_story_characters(payload: StoryCharacterDiscoverySchema):
    characters = await resolve_chat_characters(payload)
    if not characters:
        characters = [
            {
                "name": "이야기 친구",
                "role": "companion",
                "personality": "이야기를 함께 돌아보고 질문을 들어주는 다정한 친구",
                "greeting": "안녕! 나는 이야기 친구야. 동화에서 궁금했던 걸 물어봐.",
                "avatar_emoji": "✨",
            }
        ]
    return {"story_id": payload.story_id, "characters": characters}


@app.post("/story/character-chat")
async def chat_with_story_character(
    payload: StoryCharacterChatSchema,
    request: Request,
):
    character = {
        "name": str(payload.character.get("name") or "이야기 친구").strip()[:80],
        "personality": str(
            payload.character.get("personality") or "따뜻하고 용감한 마음"
        ).strip()[:240],
    }
    result = _character_chat_reply(character, payload.user_message)

    auth = None
    try:
        auth = verify_access_token(request.headers.get("authorization"))
    except Exception:
        auth = None
    story_id = str(payload.story_id or "").strip() or None
    user_id = str((auth or {}).get("uid") or "guest").strip()
    now = datetime.utcnow()
    if story_id:
        messages = []
        for message in payload.messages[-12:]:
            role = str(message.get("role") or "").strip()
            content = str(message.get("content") or "").strip()
            if role in {"user", "character"} and content:
                messages.append(
                    {
                        "story_id": story_id,
                        "user_id": user_id,
                        "character_name": character["name"],
                        "role": role,
                        "content": content[:2000],
                        "created_at": now,
                        "source": "character_chat",
                    }
                )
        messages.append(
            {
                "story_id": story_id,
                "user_id": user_id,
                "character_name": character["name"],
                "role": "character",
                "content": result["reply"],
                "created_at": now,
                "source": "character_chat",
            }
        )
        if messages:
            await messages_collection.insert_many(messages)
    return result


@app.get("/")
async def root():
    return {"message": "동화 생성 API 서버가 정상적으로 실행 중입니다."}


@app.get("/api/llm/readiness")
async def nvidia_llm_status():
    """Expose provider/model readiness without ever returning credentials."""
    return nvidia_llm_readiness()


@app.post("/api/llm/story/start")
async def nvidia_story_start(payload: Dict[str, Any], request: Request):
    authenticated_user_id(request)
    try:
        return await nvidia_generate_story_start(payload)
    except NvidiaLlmError as exc:
        logger.exception("NVIDIA story start failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/llm/story/continue")
async def nvidia_story_continue(payload: Dict[str, Any], request: Request):
    authenticated_user_id(request)
    try:
        return await nvidia_generate_story_continue(payload)
    except NvidiaLlmError as exc:
        logger.exception("NVIDIA story continuation failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/llm/psych")
async def nvidia_story_psych(payload: Dict[str, Any], request: Request):
    authenticated_user_id(request)
    try:
        return await nvidia_explain_story_choices(payload)
    except NvidiaLlmError as exc:
        logger.exception("NVIDIA story explanation failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/llm/word-meaning")
async def nvidia_word_meaning(payload: Dict[str, Any], request: Request):
    authenticated_user_id(request)
    try:
        definition = await nvidia_explain_word(payload)
        return {"definition": definition}
    except NvidiaLlmError as exc:
        logger.exception("NVIDIA word explanation failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/llm/characters")
async def nvidia_story_characters(payload: Dict[str, Any], request: Request):
    authenticated_user_id(request)
    try:
        return await nvidia_discover_characters(payload)
    except NvidiaLlmError as exc:
        logger.exception("NVIDIA character discovery failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/llm/character-chat")
async def nvidia_character_chat(payload: Dict[str, Any], request: Request):
    user_id = authenticated_user_id(request)
    try:
        result = await nvidia_chat_with_character(payload)
        story_id = str(payload.get("story_id") or "").strip()
        character = payload.get("character") if isinstance(payload.get("character"), dict) else {}
        character_name = str(character.get("name") or "이야기 친구").strip()[:80]
        history = []
        user_message = str(payload.get("user_message") or "").strip()
        if user_message:
            history.append({
                "story_id": story_id or None,
                "user_id": user_id,
                "character_name": character_name,
                "role": "user",
                "content": user_message[:2000],
                "created_at": datetime.utcnow(),
                "source": "character_chat",
            })
        history.append({
            "story_id": story_id or None,
            "user_id": user_id,
            "character_name": character_name,
            "role": "character",
            "content": result["reply"][:2000],
            "created_at": datetime.utcnow(),
            "source": "character_chat",
        })
        if history:
            try:
                await messages_collection.insert_many(history)
            except Exception as exc:
                logger.warning(
                    "Character chat history save failed (error=%s).",
                    type(exc).__name__,
                )
        return result
    except NvidiaLlmError as exc:
        logger.exception("NVIDIA character chat failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/auth/email-verifications/send")
async def send_email_verification(payload: EmailVerificationSendSchema):
    email = normalize_email(payload.email)
    if not email:
        raise HTTPException(status_code=400, detail="이메일 주소를 입력해 주세요.")
    if not smtp_is_configured() and not EMAIL_VERIFICATION_EXPOSE_CODE:
        raise HTTPException(
            status_code=503,
            detail="이메일 발송 설정이 준비되지 않았습니다. 관리자에게 문의해 주세요.",
        )

    now = datetime.utcnow()
    code = f"{secrets.randbelow(1_000_000):06d}"
    await email_verifications_collection.delete_many({"email": email})
    record = {
        "email": email,
        "code_hash": _secret_digest(code),
        "created_at": now,
        "expires_at": now + timedelta(minutes=EMAIL_VERIFICATION_TTL_MINUTES),
        "verification_expires_at": now
        + timedelta(minutes=EMAIL_VERIFICATION_TTL_MINUTES),
        "verified_at": None,
        "verification_token_hash": None,
        "attempts": 0,
    }
    insert_result = await email_verifications_collection.insert_one(record)

    if smtp_is_configured():
        try:
            await asyncio.to_thread(
                send_smtp_message,
                recipient=email,
                subject="[동화 AI] 이메일 인증번호",
                body=(
                    f"인증번호는 {code}입니다.\n"
                    f"{EMAIL_VERIFICATION_TTL_MINUTES}분 안에 입력해 주세요."
                ),
                html_body=render_email_verification_html(
                    code, EMAIL_VERIFICATION_TTL_MINUTES
                ),
            )
        except Exception as exc:
            await email_verifications_collection.delete_one({"_id": insert_result.inserted_id})
            logger.exception("Email verification delivery failed")
            raise HTTPException(
                status_code=502,
                detail="인증번호 이메일을 발송하지 못했습니다.",
            ) from exc

    response = {
        "message": "인증번호를 이메일로 발송했습니다.",
        "email": email,
        "expires_in_seconds": EMAIL_VERIFICATION_TTL_MINUTES * 60,
    }
    if EMAIL_VERIFICATION_EXPOSE_CODE and not smtp_is_configured():
        response["dev_code"] = code
    return response


@app.post("/api/auth/email-verifications/verify")
async def verify_email_code(payload: EmailVerificationVerifySchema):
    email = normalize_email(payload.email)
    if not email or not payload.code.isdigit():
        raise HTTPException(status_code=400, detail="이메일과 6자리 인증번호를 확인해 주세요.")

    now = datetime.utcnow()
    record = await email_verifications_collection.find_one(
        {"email": email, "expires_at": {"$gt": now}},
        sort=[("created_at", -1)],
    )
    if not record:
        raise HTTPException(status_code=400, detail="인증번호가 만료되었거나 없습니다.")
    if int(record.get("attempts", 0) or 0) >= 5:
        raise HTTPException(status_code=429, detail="인증번호 입력 횟수를 초과했습니다.")
    if not hmac.compare_digest(
        str(record.get("code_hash") or ""),
        _secret_digest(payload.code),
    ):
        await email_verifications_collection.update_one(
            {"_id": record["_id"]},
            {"$inc": {"attempts": 1}},
        )
        raise HTTPException(status_code=400, detail="인증번호가 일치하지 않습니다.")

    verification_token = secrets.token_urlsafe(32)
    await email_verifications_collection.update_one(
        {"_id": record["_id"]},
        {
            "$set": {
                "verified_at": now,
                "verification_token_hash": _secret_digest(verification_token),
                "verification_expires_at": now + timedelta(minutes=10),
            }
        },
    )
    return {
        "message": "이메일 인증이 완료되었습니다.",
        "email": email,
        "verification_token": verification_token,
    }


PASSWORD_RESET_TTL_MINUTES = 10
PASSWORD_RESET_RESEND_SECONDS = 60
PASSWORD_RESET_MAX_ATTEMPTS = 5


def _password_reset_digest(value: str) -> str:
    pepper = os.getenv("EMAIL_VERIFICATION_PEPPER", "").strip()
    if not pepper:
        raise HTTPException(
            status_code=503,
            detail="이메일 인증 보안 설정이 준비되지 않았습니다.",
        )
    return hmac.new(
        pepper.encode("utf-8"),
        value.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _password_reset_key(account_id: str, email: str) -> str:
    return _password_reset_digest(f"password-reset-key:{account_id.strip()}:{email}")


@app.post("/api/auth/password-reset/request")
async def request_password_reset(payload: PasswordResetRequestSchema):
    account_id = payload.account_id.strip()
    email = normalize_email(payload.email)
    if not account_id or not email:
        raise HTTPException(status_code=400, detail="아이디와 이메일을 확인해 주세요.")
    if not smtp_is_configured():
        raise HTTPException(status_code=503, detail="이메일 발송 설정이 준비되지 않았습니다.")

    now = datetime.utcnow()
    key = _password_reset_key(account_id, email)
    existing = await password_resets_collection.find_one({"key": key})
    last_sent_at = (existing or {}).get("last_sent_at")
    if isinstance(last_sent_at, datetime):
        wait_seconds = PASSWORD_RESET_RESEND_SECONDS - int((now - last_sent_at).total_seconds())
        if wait_seconds > 0:
            raise HTTPException(
                status_code=429,
                detail=f"인증번호는 {wait_seconds}초 뒤에 다시 요청할 수 있어요.",
            )

    user = await users_collection.find_one({"account_id": account_id})
    is_valid_account = bool(
        user
        and str(user.get("provider", "local")).lower() == "local"
        and safe_normalize_email(user.get("email")) == email
        and user.get("password")
    )
    code = f"{secrets.randbelow(1_000_000):06d}"
    record = {
        "key": key,
        "account_id": account_id,
        "email": email,
        "valid_account": is_valid_account,
        "code_hash": _password_reset_digest(f"password-reset-code:{key}:{code}")
        if is_valid_account
        else None,
        "token_hash": None,
        "attempts": 0,
        "created_at": now,
        "last_sent_at": now,
        "verified_at": None,
        "expires_at": now + timedelta(minutes=PASSWORD_RESET_TTL_MINUTES),
    }
    await password_resets_collection.update_one(
        {"key": key}, {"$set": record}, upsert=True
    )

    if is_valid_account:
        try:
            await asyncio.to_thread(
                send_smtp_message,
                recipient=email,
                subject="[동화 AI] 비밀번호 재설정 인증번호",
                body=(
                    f"비밀번호 재설정 인증번호는 {code}입니다.\n"
                    f"{PASSWORD_RESET_TTL_MINUTES}분 안에 입력해 주세요.\n"
                    "본인이 요청하지 않았다면 이 메일을 무시해 주세요."
                ),
            )
        except Exception:
            await password_resets_collection.delete_one({"key": key})
            logger.exception("Password reset email delivery failed")
            # Keep the response identical for matching and non-matching accounts.

    return {
        "message": "가입 정보가 일치하면 인증번호를 이메일로 보냈습니다.",
        "expires_in_seconds": PASSWORD_RESET_TTL_MINUTES * 60,
    }


@app.post("/api/auth/password-reset/verify")
async def verify_password_reset_code(payload: PasswordResetVerifySchema):
    account_id = payload.account_id.strip()
    email = normalize_email(payload.email)
    code = payload.code.strip()
    if not code.isdigit():
        raise HTTPException(status_code=400, detail="6자리 인증번호를 입력해 주세요.")

    key = _password_reset_key(account_id, email)
    record = await password_resets_collection.find_one({"key": key})
    now = datetime.utcnow()
    expires_at = (record or {}).get("expires_at")
    if (
        not record
        or not record.get("valid_account")
        or not record.get("code_hash")
        or not isinstance(expires_at, datetime)
        or expires_at <= now
    ):
        raise HTTPException(status_code=400, detail="인증번호가 만료되었거나 일치하지 않습니다.")
    if int(record.get("attempts", 0) or 0) >= PASSWORD_RESET_MAX_ATTEMPTS:
        raise HTTPException(status_code=429, detail="인증번호 입력 횟수를 초과했습니다.")

    expected_hash = _password_reset_digest(f"password-reset-code:{key}:{code}")
    if not hmac.compare_digest(str(record["code_hash"]), expected_hash):
        await password_resets_collection.update_one(
            {"_id": record["_id"]}, {"$inc": {"attempts": 1}}
        )
        raise HTTPException(status_code=400, detail="인증번호가 만료되었거나 일치하지 않습니다.")

    reset_token = secrets.token_urlsafe(32)
    await password_resets_collection.update_one(
        {"_id": record["_id"]},
        {
            "$set": {
                "code_hash": None,
                "verified_at": now,
                "token_hash": _password_reset_digest(f"password-reset-token:{reset_token}"),
                "expires_at": now + timedelta(minutes=PASSWORD_RESET_TTL_MINUTES),
            }
        },
    )
    return {"reset_token": reset_token, "message": "이메일 인증이 완료되었습니다."}


@app.post("/api/auth/password-reset/confirm")
async def confirm_password_reset(payload: PasswordResetConfirmSchema):
    password = payload.new_password
    strong_password = (
        9 <= len(password) <= 16
        and re.search(r"[A-Za-z]", password)
        and re.search(r"\d", password)
        and re.search(r"[!@#$%^&*(),.?\":{}|<>]", password)
    )
    if not strong_password:
        raise HTTPException(
            status_code=400,
            detail="비밀번호는 영문, 숫자, 특수문자를 포함한 9~16자여야 합니다.",
        )

    token_hash = _password_reset_digest(f"password-reset-token:{payload.reset_token.strip()}")
    now = datetime.utcnow()
    record = await password_resets_collection.find_one(
        {"token_hash": token_hash, "verified_at": {"$ne": None}, "expires_at": {"$gt": now}}
    )
    if not record:
        raise HTTPException(status_code=400, detail="비밀번호 재설정 인증이 만료되었어요. 다시 진행해 주세요.")

    user = await users_collection.find_one({"account_id": record["account_id"]})
    if (
        not user
        or str(user.get("provider", "local")).lower() != "local"
        or safe_normalize_email(user.get("email")) != record.get("email")
    ):
        await password_resets_collection.delete_one({"_id": record["_id"]})
        raise HTTPException(status_code=400, detail="계정 정보를 확인할 수 없습니다. 다시 진행해 주세요.")

    await users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": {"password": hash_password(password), "password_updated_at": now}},
    )
    await password_resets_collection.delete_one({"_id": record["_id"]})
    return {"message": "비밀번호를 변경했습니다. 새 비밀번호로 로그인해 주세요."}


@app.get("/api/auth/session")
async def get_auth_session(request: Request):
    user = await authenticated_user_profile(request)
    return {
        "id": str(user["_id"]),
        "account_id": user.get("account_id") or authenticated_account_id(request),
        "nickname": user.get("nickname"),
        "provider": user.get("provider", "local"),
        "email": user.get("email"),
        "phone": user.get("phone"),
        "address": user.get("address"),
    }


@app.post("/api/auth/social/{provider}")
async def login_with_verified_social_token(provider: str, payload: SocialTokenSchema):
    provider = provider.strip().lower()
    profile = await verify_social_token(
        provider, payload.token, token_type=payload.token_type or "provider"
    )
    subject = str(profile.get("id") or "").strip()
    if not subject or is_admin_account_id(subject):
        raise HTTPException(status_code=401, detail="소셜 계정을 확인하지 못했습니다.")
    user = await users_collection.find_one({"account_id": subject})
    if not user:
        legacy_field = "social_id" if provider == "google" else "kakao_id"
        user = await users_collection.find_one({"provider": provider, legacy_field: subject})
    now = datetime.utcnow()
    if user:
        if str(user.get("provider") or "local").lower() != provider:
            raise HTTPException(status_code=409, detail="다른 로그인 방식으로 가입된 계정입니다.")
        if account_is_blocked(user):
            raise HTTPException(status_code=403, detail="현재 사용할 수 없는 계정입니다.")
        await users_collection.update_one({"_id": user["_id"]}, {"$set": {"last_login": now}})
    else:
        user = {"account_id": subject, "provider": provider, "provider_id": subject,
                "nickname": str(profile.get("nickname") or "동화 친구")[:80],
                "email": normalize_email(profile.get("email")), "password": None,
                "social_info": {"provider": provider, "social_id": subject},
                "account_status": "active", "warning_count": 0, "report_count": 0,
                "schema_version": 2, "created_at": now, "last_login": now}
        try:
            result = await users_collection.insert_one(user)
        except DuplicateKeyError as error:
            raise HTTPException(status_code=409, detail="이미 가입된 계정입니다. 다시 로그인해 주세요.") from error
        user["_id"] = result.inserted_id
    token_user = {**user, "account_id": user.get("account_id") or subject}
    return {"id": str(user["_id"]), "account_id": token_user["account_id"],
            "nickname": user.get("nickname"), "provider": provider, "email": user.get("email"),
            "phone": user.get("phone"), "address": user.get("address"),
            "access_token": issue_access_token(token_user), "token_type": "bearer"}


class AccountIdCheckSchema(BaseModel):
    account_id: str


def normalize_signup_id(value: str) -> str:
    account_id = value.strip()
    if not account_id or len(account_id) > 120 or any(c.isspace() for c in account_id):
        raise HTTPException(status_code=422, detail="아이디는 공백 없이 1~120자로 입력해 주세요.")
    return account_id


@app.post("/api/users/check-id")
async def check_signup_account_id(payload: AccountIdCheckSchema):
    account_id = normalize_signup_id(payload.account_id)
    if is_admin_account_id(account_id):
        return {"available": False}
    return {"available": await users_collection.find_one({"account_id": account_id}, {"_id": 1}) is None}


@app.post("/api/users/register", response_description="Register user")
async def register_user(user: UserSchema):
    user.account_id = normalize_signup_id(user.account_id)
    if user.provider != "local":
        raise HTTPException(status_code=403, detail="소셜 로그인은 인증된 로그인 API를 이용해 주세요.")
    if is_admin_account_id(user.account_id):
        raise HTTPException(
            status_code=403,
            detail="The administrator account ID is reserved.",
        )
    password = user.password or ""
    if not (9 <= len(password) <= 16 and re.search(r"[A-Za-z]", password)
            and re.search(r"[0-9]", password)
            and re.search(r'''[!@#\$%^&*(),.?":{}|<>]''', password)):
        raise HTTPException(status_code=422, detail="비밀번호는 영문, 숫자, 특수문자를 포함한 9~16자여야 합니다.")
    user.nickname = user.nickname.strip()
    if not user.nickname or len(user.nickname) > 80:
        raise HTTPException(status_code=422, detail="이름은 1~80자로 입력해 주세요.")
    if user.birth:
        try:
            birth = datetime.strptime(user.birth, "%Y-%m-%d")
            if birth.strftime("%Y-%m-%d") != user.birth or birth.date() > datetime.utcnow().date():
                raise ValueError("invalid birth date")
        except ValueError:
            raise HTTPException(status_code=422, detail="생년월일은 YYYY-MM-DD 형식의 과거 날짜로 입력해 주세요.")
    existing = await users_collection.find_one({"account_id": user.account_id})
    if existing:
        raise HTTPException(status_code=409, detail="이미 사용 중인 아이디입니다.")
    email = normalize_email(user.email)
    if user.provider == "local" and email:
        await consume_email_verification_token(email, user.email_verification_token)
    user_dict = user.model_dump(exclude={"email_verification_token"})
    user_dict["email"] = email
    if user_dict.get("password"):
        user_dict["password"] = hash_password(user_dict["password"])
    user_dict.pop("email_verification_token", None)
    user_dict["social_info"] = {
        "provider": user.provider,
        "social_id": user.provider_id or user.account_id,
    }
    user_dict["last_login"] = None
    user_dict["account_status"] = "active"
    user_dict["warning_count"] = 0
    user_dict["report_count"] = 0
    user_dict["schema_version"] = 2

    try:
        result = await users_collection.insert_one(user_dict)
    except DuplicateKeyError as error:
        raise HTTPException(status_code=409, detail="이미 사용 중인 아이디입니다.") from error

    if result.inserted_id:
        created_user = {**user_dict, "_id": result.inserted_id}
        return {
            "message": f"{user.nickname}?? ?뚯썝媛?낆씠 ?깃났?곸쑝濡??꾨즺?섏뿀?듬땲??",
            "account_id": user.account_id,
            "id": str(result.inserted_id),
            "status": "created",
            "access_token": issue_access_token(created_user),
            "token_type": "bearer",
        }

    raise HTTPException(status_code=500, detail="?뚯썝媛???곗씠?곕쿋?댁뒪 ??μ뿉 ?ㅽ뙣?덉뒿?덈떎.")


@app.post("/api/users/login", response_description="User login")
async def login_user(login_data: LoginSchema):
    user = await users_collection.find_one({"account_id": login_data.account_id})
    if not user:
        raise HTTPException(status_code=404, detail="媛?낅맂 怨꾩젙??李얠쓣 ???놁뒿?덈떎.")
    if user.get("account_status") == "deleted":
        raise HTTPException(status_code=410, detail="탈퇴한 계정입니다.")
    if account_is_blocked(user):
        raise HTTPException(status_code=403, detail="현재 사용할 수 없는 계정입니다.")

    provider = user.get("provider", "local")
    if provider != "local":
        raise HTTPException(
            status_code=400,
            detail="??怨꾩젙? ?쇰컲 濡쒓렇?몄씠 ?꾨땶 ?뚯뀥 濡쒓렇?몄쓣 ?ъ슜?댁빞 ?⑸땲??",
        )

    saved_password = user.get("password")
    if not saved_password:
        raise HTTPException(status_code=400, detail="鍮꾨?踰덊샇媛 ?ㅼ젙?섏? ?딆? 怨꾩젙?낅땲??")
    saved_password = str(saved_password)

    if not verify_password(login_data.password, saved_password):
        raise HTTPException(status_code=401, detail="鍮꾨?踰덊샇媛 ?쇱튂?섏? ?딆뒿?덈떎.")

    update_fields = {"last_login": datetime.utcnow()}
    if not saved_password.startswith(f"{PASSWORD_ALGORITHM}$"):
        update_fields["password"] = hash_password(login_data.password)

    await users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": update_fields},
    )

    return {
        "message": f'{user.get("nickname", "User")} welcome back.',
        "id": str(user["_id"]),
        "account_id": user.get("account_id"),
        "nickname": user.get("nickname"),
        "email": user.get("email"),
        "provider": provider,
        "phone": user.get("phone"),
        "address": user.get("address"),
        "access_token": issue_access_token(user),
        "token_type": "bearer",
    }


@app.delete("/api/users/{account_id}", response_description="Withdraw user account")
async def withdraw_user_account(
    account_id: str,
    withdrawal: AccountWithdrawalSchema,
):
    user = await users_collection.find_one({"account_id": account_id})
    if not user:
        raise HTTPException(status_code=404, detail="가입된 계정을 찾을 수 없습니다.")
    if is_admin_account_id(user.get("account_id")):
        raise HTTPException(status_code=400, detail="관리자 계정은 탈퇴할 수 없습니다.")
    if user.get("account_status") == "deleted":
        return {
            "message": "이미 탈퇴 처리된 계정입니다.",
            "user_id": str(user["_id"]),
            "status": "deleted",
        }

    if user.get("provider", "local") == "local":
        if not withdrawal.password:
            raise HTTPException(status_code=400, detail="비밀번호를 입력해야 합니다.")
        saved_password = str(user.get("password") or "")
        if not saved_password or not verify_password(withdrawal.password, saved_password):
            raise HTTPException(status_code=401, detail="비밀번호가 일치하지 않습니다.")

    result = await soft_delete_user_account(
        user,
        reason=withdrawal.reason,
        deleted_by="self",
    )
    return {"message": "회원 탈퇴와 개인정보 익명화가 완료되었습니다.", **result}


@app.put("/api/users/{account_id}/profile", response_description="?좎? 異붽? ?뺣낫 ?낅뜲?댄듃")
async def update_user_profile(account_id: str, update_data: UserUpdateSchema):
    existing_user = await users_collection.find_one({"account_id": account_id})
    if not existing_user:
        raise HTTPException(status_code=404, detail="媛?낅맂 怨꾩젙??李얠쓣 ???놁뒿?덈떎.")

    current_email = normalize_email(existing_user.get("email"))
    email_was_sent = "email" in update_data.model_fields_set
    requested_email = (
        normalize_email(update_data.email) if email_was_sent else current_email
    )
    if email_was_sent and requested_email != current_email:
        if requested_email:
            await consume_email_verification_token(
                requested_email,
                update_data.email_verification_token,
            )

        duplicate = await users_collection.find_one(
            {
                "email": requested_email,
                "account_id": {"$ne": account_id},
                "account_status": {"$ne": "deleted"},
            },
            {"_id": 1},
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="이미 사용 중인 이메일입니다.")

    update_dict = {}
    for key, value in update_data.model_dump(
        exclude={"email_verification_token"},
        exclude_unset=True,
    ).items():
        if value is None:
            continue
        if isinstance(value, str):
            value = value.strip()
        if key == "email":
            value = requested_email
        update_dict[key] = value

    if not update_dict:
        return {
            "message": "?낅뜲?댄듃???뺣낫媛 ?놁뒿?덈떎.",
            "id": str(existing_user["_id"]),
            "account_id": existing_user.get("account_id"),
            "nickname": existing_user.get("nickname"),
            "email": existing_user.get("email"),
            "provider": existing_user.get("provider", "local"),
            "phone": existing_user.get("phone"),
            "address": existing_user.get("address"),
        }

    await users_collection.update_one(
        {"account_id": account_id},
        {"$set": update_dict},
    )

    user = await users_collection.find_one({"account_id": account_id})
    if user:
        return {
            "message": "?꾨줈???뺣낫媛 ??λ릺?덉뒿?덈떎.",
            "id": str(user["_id"]),
            "account_id": user.get("account_id"),
            "nickname": user.get("nickname"),
            "email": user.get("email"),
            "provider": user.get("provider", "local"),
            "phone": user.get("phone"),
            "address": user.get("address"),
        }

    return {"message": "??λ맂 ?댁뿭???녾굅???대? 理쒖떊 ?곹깭?낅땲??"}


@app.patch("/api/users/{account_id}/password", response_description="Change password")
async def change_password(account_id: str, password_data: PasswordChangeSchema):
    user = await users_collection.find_one({"account_id": account_id})
    if not user:
        raise HTTPException(status_code=404, detail="媛?낅맂 怨꾩젙??李얠쓣 ???놁뒿?덈떎.")

    if user.get("provider", "local") != "local":
        raise HTTPException(status_code=400, detail="?뚯뀥 濡쒓렇??怨꾩젙? 鍮꾨?踰덊샇瑜?蹂寃쏀븷 ???놁뒿?덈떎.")

    saved_password = user.get("password")
    if not saved_password or not verify_password(
        password_data.current_password,
        str(saved_password),
    ):
        raise HTTPException(status_code=401, detail="?꾩옱 鍮꾨?踰덊샇媛 ?쇱튂?섏? ?딆뒿?덈떎.")

    new_password = password_data.new_password.strip()
    if len(new_password) < 9:
        raise HTTPException(status_code=400, detail="??鍮꾨?踰덊샇??9???댁긽?댁뼱???⑸땲??")

    await users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": {"password": hash_password(new_password)}},
    )
    return {"message": "鍮꾨?踰덊샇媛 蹂寃쎈릺?덉뒿?덈떎."}


@app.get("/api/users/by-account/{account_id}", response_description="怨꾩젙 ID濡??좎? 議고쉶")
async def get_user_by_account(account_id: str):
    user = await users_collection.find_one({"account_id": account_id})
    if not user:
        raise HTTPException(status_code=404, detail="?대떦 怨꾩젙??李얠쓣 ???놁뒿?덈떎.")

    return {
        "id": str(user["_id"]),
        "account_id": user.get("account_id"),
        "nickname": user.get("nickname"),
        "email": user.get("email"),
        "provider": user.get("provider", "local"),
        "phone": user.get("phone"),
        "address": user.get("address"),
    }


def serialize_scene(scene: dict, fallback_step: int = 1):
    story_text = scene.get("content")
    if story_text is None:
        story_text = scene.get("story_text") or scene.get("text", "")
    choice_made = scene.get("user_choice")
    if choice_made is None:
        choice_made = scene.get("choice_made") or scene.get("chosen")
    return {
        "step_number": scene.get("step_number", fallback_step),
        "story_text": story_text or "",
        "choice_made": choice_made,
        "offered_choices": scene.get("options") or scene.get("choices") or [],
        "selected_choice_emotion": scene.get("selected_choice_emotion"),
        "story_emotion": scene.get("story_emotion"),
        "scene_contract": scene.get("scene_contract"),
        "video_url": scene.get("video_url"),
        "image_url": scene.get("image_url"),
        "media_job_id": serialize_object_id(scene.get("media_job_id")),
        "media_status": scene.get("media_status"),
        "media_error": scene.get("media_error"),
        "created_at": serialize_datetime(scene.get("created_at")),
    }


def serialize_vocabulary(vocab: dict):
    word = vocab.get("word")
    if word is None:
        word = vocab.get("hard", "")
    meaning = vocab.get("meaning")
    if meaning is None:
        meaning = vocab.get("definition", "")
    easy = vocab.get("easy") or meaning
    return {
        "id": str(vocab.get("_id", "")),
        "user_id": str(vocab.get("user_id", "")),
        "origin_story_id": str(vocab.get("origin_story_id", "")),
        "hard": word or "",
        "easy": easy or "",
        "definition": meaning or "",
        "source_story_title": vocab.get("origin_story_title") or vocab.get("source_story_title"),
        "created_at": serialize_datetime(vocab.get("saved_at") or vocab.get("created_at")),
    }


def serialize_story(
    story: dict,
    vocabularies: Optional[list] = None,
    *,
    is_shared: Optional[bool] = None,
):
    scenes = story.get("scenes", [])
    sorted_scenes = sorted(
        scenes,
        key=lambda item: item.get("step_number", 0),
    )
    generation_meta = story.get("generation_meta") or {}
    prompt_inputs = generation_meta.get("prompt_inputs") or {}
    pending_choices = story.get("pending_choices")
    if not pending_choices and story.get("mode") == "branching":
        last_scene = sorted_scenes[-1] if sorted_scenes else {}
        pending_choices = (last_scene.get("choices") or []) if story.get("status") != "completed" else []
    overrides = story.get("character_overrides") or {}
    if story.get("mode") == "branching" and story.get("character_key") and not overrides.get("hero"):
        overrides = {**overrides, "hero": str(story["character_key"])}
    return {
        "id": str(story["_id"]),
        "user_id": str(story.get("user_id", "")),
        "title": story.get("title", "?쒕ぉ ?녿뒗 ?숉솕"),
        "genre": story.get("genre", "?숉솕"),
        "age": story.get("target_age") or story.get("age", ""),
        "prompt": prompt_inputs.get("title", story.get("prompt", story.get("title", ""))),
        "characters": story.get("characters", {}),
        "character_overrides": overrides,
        "story_cast": story.get("story_cast", []),
        "story_plan": story.get("story_plan"),
        "ai_story_id": story.get("ai_story_id"),
        "runtime_state": story.get("runtime_state"),
        "pending_choices": pending_choices or [],
        "pending_choice_emotions": story.get("pending_choice_emotions", []),
        "read_progress": story.get("read_progress", max(1, len(sorted_scenes))),
        "completed": story_is_completed(story),
        "is_shared": bool(story.get("is_shared", False) if is_shared is None else is_shared),
        "created_at": serialize_datetime(story.get("created_at")),
        "scenes": [serialize_scene(scene, index) for index, scene in enumerate(sorted_scenes, 1)],
        "assembled_video_url": story.get("assembled_video_url"),
        "assembled_video_status": story.get("assembled_video_status") or (
            "completed" if story.get("assembled_video_url") else None
        ),
        "assembled_video_error": story.get("assembled_video_error"),
        "vocab": [serialize_vocabulary(vocab) for vocab in vocabularies or []],
    }


@app.get("/api/users/{user_id}/stories", response_description="?ъ슜???숉솕 紐⑸줉 議고쉶")
async def list_user_stories(user_id: str):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")

    user = await users_collection.find_one({"_id": ObjectId(user_id)})
    owners = story_owner_ids(user) if user else [user_id, ObjectId(user_id)]
    stories = await stories_collection.find({"user_id": {"$in": owners}}).to_list(length=200)
    stories.sort(key=lambda item: serialize_datetime(item.get("created_at")), reverse=True)

    story_ids = [story["_id"] for story in stories]
    story_id_strings = [str(story_id) for story_id in story_ids]
    shared_story_ids = set()
    if story_id_strings:
        shared_posts = await community_posts_collection.find(
            {
                "story_id": {"$in": story_id_strings},
                "is_hidden": {"$ne": True},
            },
            {"story_id": 1},
        ).to_list(length=1000)
        shared_story_ids = {
            str(post.get("story_id"))
            for post in shared_posts
            if post.get("story_id")
        }
    vocabularies_by_story = {}
    if story_ids:
        vocabularies = await vocabularies_collection.find(
            {"origin_story_id": story_id_filter(story_ids)},
        ).to_list(length=1000)
        for vocab in vocabularies:
            key = str(vocab.get("origin_story_id", ""))
            vocabularies_by_story.setdefault(key, []).append(vocab)

    return {
        "stories": [
            serialize_story(
                story,
                vocabularies_by_story.get(str(story["_id"]), []),
                is_shared=str(story["_id"]) in shared_story_ids,
            )
            for story in stories
        ]
    }


@app.post("/api/stories/create", response_description="?덈줈???숉솕 ?몄뀡 ?앹꽦")
async def create_story(story: StorySchema, request: Request):
    if not ObjectId.is_valid(story.user_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")
    if story.user_id != authenticated_user_id(request):
        raise HTTPException(status_code=403, detail="You can only create your own stories.")

    now = story.created_at or datetime.utcnow()
    user = await users_collection.find_one({"_id": ObjectId(story.user_id)})
    characters = normalize_story_characters(story.characters)
    character_overrides = normalize_story_character_overrides(
        story.character_overrides
    )
    story_cast = await build_persistent_story_cast(
        characters,
        story.genre,
        character_overrides,
    )
    story_dict = {
        "user_id": story.user_id,
        "author_nickname": (user or {}).get("nickname", "?숉솕 移쒓뎄"),
        "genre": story.genre,
        "target_age": story.age,
        "difficulty": "蹂댄넻",
        "title": story.title,
        "emoji": GENRE_EMOJIS.get(story.genre, "?뱰"),
        "scenes": [],
        "read_progress": story.read_progress,
        "ai_story_id": story.ai_story_id,
        "runtime_state": story.runtime_state,
        "pending_choices": story.pending_choices,
        "pending_choice_emotions": story.pending_choice_emotions,
        "completed": False,
        "is_shared": False,
        "likes": 0,
        "comments": [],
        "community_post_id": None,
        "characters": characters,
        "character_overrides": character_overrides,
        "story_cast": story_cast,
        "character_identity_locked": bool(story_cast),
        "generation_status": "in_progress",
        "generation_meta": {
            "text_model": "fairytale-app",
            "tts_enabled": False,
            "image_pipeline": "external",
            "video_pipeline": "external",
            "prompt_inputs": {
                "genre": story.genre,
                "target_age": story.age,
                "difficulty": "蹂댄넻",
                "title": story.prompt or story.title,
            },
        },
        "created_at": now,
        "updated_at": now,
        "schema_version": 1,
    }

    result = await stories_collection.insert_one(story_dict)
    if result.inserted_id:
        return {
            "message": "?덈줈???숉솕 ?앹꽦 ?꾨줈?몄뒪媛 媛쒖떆?섏뿀?듬땲??",
            "story_id": str(result.inserted_id),
        }

    raise HTTPException(status_code=500, detail="?숉솕 ?몄뀡 ?앹꽦 ?곗씠?곕쿋?댁뒪 ?ㅻ쪟")


@app.get("/api/users/{user_id}/journey-videos")
async def list_user_journey_videos(user_id: str, request: Request):
    user = await authenticated_user_profile(request)
    owners = story_owner_ids(user)
    if user_id not in {str(value) for value in owners}:
        raise HTTPException(status_code=403, detail="Only the signed-in user's videos are available.")
    stories = await stories_collection.find(
        {"user_id": {"$in": owners}},
        {
            "assembled_video_url": 1,
            "assembled_video_status": 1,
            "assembled_video_error": 1,
            "assembled_video_updated_at": 1,
        },
    ).to_list(length=200)
    return {
        "videos": [
            {
                "story_id": str(story["_id"]),
                "status": story.get("assembled_video_status") or (
                    "completed" if story.get("assembled_video_url") else None
                ),
                "video_url": story.get("assembled_video_url"),
                "error": story.get("assembled_video_error"),
                "updated_at": serialize_datetime(story.get("assembled_video_updated_at")),
            }
            for story in stories
        ]
    }


@app.put("/api/stories/{story_id}/reading-state")
async def save_story_reading_state(story_id: str, payload: StoryReadingStateSchema, request: Request):
    await require_story_owner(story_id, request)
    fields = payload.model_dump()
    fields["generation_status"] = "completed" if payload.completed else "in_progress"
    fields["updated_at"] = datetime.utcnow()
    await stories_collection.update_one({"_id": ObjectId(story_id)}, {"$set": fields})
    if payload.completed:
        try:
            await enqueue_story_journey_video(story_id)
        except Exception:
            logger.exception("Could not enqueue the completed story video for %s", story_id)
    return {"story_id": story_id, "saved": True}


@app.get("/api/stories/{story_id}/emotion-analysis")
async def story_emotion_analysis(story_id: str, request: Request):
    story = await require_story_owner(story_id, request)
    scenes = story.get("scenes") or []
    if not any(scene.get("user_choice") or scene.get("choice_made") for scene in scenes):
        raise HTTPException(status_code=409, detail="분석할 선택 기록이 아직 없습니다.")
    return stored_choice_emotion_report(story)


@app.get("/api/stories/{story_id}/psych-analysis")
async def get_story_psych_analysis(story_id: str, request: Request):
    story = await require_story_owner(story_id, request)
    return {
        "story_id": story_id,
        "psych_result": story.get("psych_analysis_result"),
        "analysis_key": story.get("psych_analysis_key"),
    }


@app.put("/api/stories/{story_id}/psych-analysis")
async def save_story_psych_analysis(
    story_id: str,
    payload: StoryPsychAnalysisSchema,
    request: Request,
):
    await require_story_owner(story_id, request)
    encoded = json.dumps(
        payload.psych_result,
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    if len(encoded) > 64 * 1024:
        raise HTTPException(status_code=413, detail="해설 결과가 너무 큽니다.")
    await stories_collection.update_one(
        {"_id": ObjectId(story_id)},
        {
            "$set": {
                "psych_analysis_result": payload.psych_result,
                "psych_analysis_key": payload.analysis_key,
                "psych_analysis_updated_at": datetime.utcnow(),
            }
        },
    )
    return {"story_id": story_id, "saved": True}


def emotion_scenes_fingerprint(scenes):
    relevant = [{"step_number": s.get("step_number", 0),
                 "content": str(s.get("content") or "")[:12000],
                 "choice": str(s.get("user_choice") or s.get("choice_made") or "")[:1000]}
                for s in scenes if isinstance(s, dict)]
    payload = json.dumps(relevant, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def stored_choice_emotion_report(story):
    raw_scenes = story.get("scenes") or []
    scenes = sorted(raw_scenes, key=lambda scene: scene.get("step_number", 0))
    selected_scenes = [
        scene for scene in scenes
        if isinstance(scene, dict) and (scene.get("user_choice") or scene.get("choice_made"))
    ]
    saved = story.get("choice_emotion_report") or {}
    if not isinstance(saved, dict):
        saved = {}
    cached_report = saved.get("report")
    cached_items = cached_report.get("items") if isinstance(cached_report, dict) else None
    cache_matches = saved.get("fingerprint") == emotion_scenes_fingerprint(raw_scenes)
    cache_is_prefix = (
        not cache_matches
        and isinstance(cached_items, list)
        and len(selected_scenes) > len(cached_items)
    )
    if (cache_matches
            and isinstance(cached_items, list)
            and len(cached_items) >= len(selected_scenes)):
        return cached_report

    items_by_step = {}
    if (cache_matches or cache_is_prefix) and isinstance(cached_items, list):
        for index, item in enumerate(cached_items):
            if not isinstance(item, dict) or not isinstance(item.get("scores"), dict):
                continue
            step = item.get("step")
            step = step if isinstance(step, int) and step > 0 else index + 1
            items_by_step[step] = dict(item, step=step)

    for ordinal, scene in enumerate(selected_scenes, start=1):
        emotion = scene.get("selected_choice_emotion")
        scores = emotion.get("scores") if isinstance(emotion, dict) else None
        if not isinstance(scores, dict):
            continue
        valid_scores = {
            str(label): float(score)
            for label, score in scores.items()
            if isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= 1
        }
        if not valid_scores:
            continue
        label = str(emotion.get("primary_emotion") or "")
        items_by_step[ordinal] = {
            "step": ordinal,
            "label": label or None,
            "status": "classified" if label else "uncertain",
            "scores": valid_scores,
        }

    items = [items_by_step[key] for key in sorted(items_by_step)]
    model = (
        cached_report.get("model") if isinstance(cached_report, dict)
        else "한국어 대화 감정분류 v1 (KLUE-RoBERTa)"
    )
    return {
        "model": model,
        "items": items,
        "scope": "문장 표현의 추정이며 아이의 감정이나 심리 진단이 아닙니다. 동화 선택지 성능은 검증되지 않았습니다.",
        "missing_choices": max(0, len(selected_scenes) - len(items)),
    }


def summarize_choice_emotions(stories, temporary_analyses=()):
    totals, counts, models = {}, {}, set()
    groups = {}
    pending_ids = []
    pending_temporary_ids = []
    analyzed = decisions = eligible = temporary_eligible = 0

    def add_report(report, record_id, *, temporary=False, title="", recorded_at=None):
        nonlocal analyzed, decisions
        items = report.get("items") if isinstance(report, dict) else None
        if not items:
            if record_id is not None:
                (pending_temporary_ids if temporary else pending_ids).append(str(record_id))
            return
        analyzed += 1
        model = str(report.get("model") or "알 수 없는 모델")
        models.add(model)
        story_groups = {}
        for item in items:
            scores = item.get("scores") if isinstance(item, dict) else None
            if not isinstance(scores, dict):
                continue
            valid = {str(key): float(value) for key, value in scores.items()
                     if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1}
            if not valid:
                continue
            decisions += 1
            labels = tuple(sorted(valid))
            group = groups.setdefault((model, labels), {"totals": {}, "decisions": 0, "trend": []})
            story_group = story_groups.setdefault((model, labels), {"totals": {}, "decisions": 0})
            group["decisions"] += 1
            story_group["decisions"] += 1
            for key, value in valid.items():
                totals[key] = totals.get(key, 0.0) + value
                counts[key] = counts.get(key, 0) + 1
                group["totals"][key] = group["totals"].get(key, 0.0) + value
                story_group["totals"][key] = story_group["totals"].get(key, 0.0) + value
        for key, story_group in story_groups.items():
            groups[key]["trend"].append({
                "story_id": str(record_id or ""),
                "title": str(title or "동화"),
                "recorded_at": serialize_optional_datetime(recorded_at),
                "averages": {label: value / story_group["decisions"]
                             for label, value in story_group["totals"].items()},
            })
        if report.get("missing_choices") and record_id is not None:
            (pending_temporary_ids if temporary else pending_ids).append(str(record_id))

    for story in stories:
        scenes = story.get("scenes") or []
        if not any(isinstance(scene, dict) and (scene.get("user_choice") or scene.get("choice_made")) for scene in scenes):
            continue
        eligible += 1
        report = stored_choice_emotion_report(story)
        add_report(report, story.get("_id"), title=story.get("title"),
                   recorded_at=story.get("updated_at") or story.get("created_at"))

    for record in temporary_analyses:
        scenes = record.get("scenes") or []
        has_saved_choice = any(
            isinstance(scene, dict)
            and str(scene.get("user_choice") or "").strip()
            for scene in scenes
        )
        if not has_saved_choice and not (record.get("choice_count") or 0):
            continue
        eligible += 1
        temporary_eligible += 1
        add_report(record.get("report"), record.get("temporary_story_id"), temporary=True,
                   title=record.get("title"),
                   recorded_at=record.get("updated_at") or record.get("created_at"))

    return {"total_stories": eligible, "analyzed_stories": analyzed,
            "decisions": decisions, "models": sorted(models),
            "pending_story_ids": pending_ids,
            "temporary_stories": temporary_eligible,
            "pending_temporary_story_ids": pending_temporary_ids,
            "averages": {key: value / counts[key] for key, value in totals.items()},
            "groups": [
                {"model": model, "labels": list(labels), "decisions": group["decisions"],
                 "averages": {key: value / group["decisions"] for key, value in group["totals"].items()},
                 "trend": sorted(group["trend"], key=lambda point: point["recorded_at"] or "")[-5:]}
                for (model, labels), group in sorted(groups.items(), key=lambda item: (item[0][0], item[0][1]))
            ]}


@app.get("/api/users/{user_id}/emotion-summary")
async def user_emotion_summary(user_id: str, request: Request):
    if user_id != authenticated_user_id(request):
        raise HTTPException(status_code=403, detail="본인의 분석 결과만 조회할 수 있습니다.")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID.")
    stories = await stories_collection.find({"user_id": user_id_filter(user_id)}).to_list(length=None)
    temporary_analyses = await temporary_emotion_analyses_collection.find(
        {"user_id": user_id},
        {"_id": 0, "temporary_story_id": 1, "choice_count": 1, "report": 1,
         "title": 1, "updated_at": 1, "created_at": 1},
    ).to_list(length=None)
    return summarize_choice_emotions(stories, temporary_analyses)


@app.post("/api/users/{user_id}/temporary-emotion-analyses")
async def save_temporary_emotion_analysis(
    user_id: str,
    payload: TemporaryEmotionAnalysisSchema,
    request: Request,
):
    owner_id = authenticated_user_id(request)
    if user_id != owner_id:
        raise HTTPException(status_code=403, detail="본인의 분석 결과만 저장할 수 있습니다.")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID.")

    scenes = [scene.model_dump() for scene in payload.scenes]
    if not any(str(scene.get("user_choice") or "").strip() for scene in scenes):
        raise HTTPException(status_code=409, detail="분석할 선택 기록이 아직 없습니다.")

    try:
        report = await asyncio.to_thread(analyze_choices, scenes)
    except Exception as exc:
        logger.warning(
            "Temporary emotion classifier request failed: %s",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=502,
            detail="감정 분류 모델 서버에 연결하지 못했습니다.",
        ) from exc

    if not report.get("items"):
        raise HTTPException(
            status_code=502,
            detail="감정 분류 모델이 분석 결과를 반환하지 않았습니다.",
        )

    now = datetime.utcnow()
    record = {
        "user_id": user_id,
        "temporary_story_id": payload.temporary_story_id,
        "title": payload.title,
        "scenes": scenes,
        "choice_count": sum(
            bool(str(scene.get("user_choice") or "").strip()) for scene in scenes
        ),
        "report": report,
        "updated_at": now,
    }
    await temporary_emotion_analyses_collection.update_one(
        {"user_id": user_id, "temporary_story_id": payload.temporary_story_id},
        {
            "$set": record,
            "$unset": {"psych_result": ""},
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    return {
        "temporary_story_id": payload.temporary_story_id,
        "title": payload.title,
        "saved": True,
        "report": report,
        "updated_at": now.isoformat(),
    }


@app.put(
    "/api/users/{user_id}/temporary-emotion-analyses/{temporary_story_id}"
)
async def save_temporary_emotion_explanation(
    user_id: str,
    temporary_story_id: str,
    payload: TemporaryEmotionExplanationSchema,
    request: Request,
):
    owner_id = authenticated_user_id(request)
    if user_id != owner_id:
        raise HTTPException(status_code=403, detail="본인의 분석 결과만 저장할 수 있습니다.")
    encoded = json.dumps(payload.psych_result, ensure_ascii=False, default=str).encode("utf-8")
    if len(encoded) > 64 * 1024:
        raise HTTPException(status_code=413, detail="해설 결과가 너무 큽니다.")
    result = await temporary_emotion_analyses_collection.update_one(
        {"user_id": user_id, "temporary_story_id": temporary_story_id},
        {"$set": {"psych_result": payload.psych_result, "updated_at": datetime.utcnow()}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="저장된 임시 감정 분석 결과가 없습니다.")
    return {"saved": True, "temporary_story_id": temporary_story_id}


@app.get(
    "/api/users/{user_id}/temporary-emotion-analyses/{temporary_story_id}"
)
async def get_temporary_emotion_analysis(
    user_id: str,
    temporary_story_id: str,
    request: Request,
):
    owner_id = authenticated_user_id(request)
    if user_id != owner_id:
        raise HTTPException(status_code=403, detail="본인의 분석 결과만 조회할 수 있습니다.")
    record = await temporary_emotion_analyses_collection.find_one(
        {"user_id": user_id, "temporary_story_id": temporary_story_id},
        {"_id": 0},
    )
    if not record:
        raise HTTPException(
            status_code=404,
            detail="저장된 임시 감정 분석 결과가 없습니다.",
        )
    created_at = record.get("created_at")
    updated_at = record.get("updated_at")
    return {
        **record,
        "created_at": created_at.isoformat() if created_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
    }


@app.put(
    "/api/stories/{story_id}/characters",
    response_description="Save and lock story character identities",
)
async def save_story_characters(
    story_id: str,
    payload: StoryCharactersSchema,
    request: Request,
):
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="Invalid story_id.")
    story_object_id = ObjectId(story_id)
    story = await stories_collection.find_one({"_id": story_object_id})
    if not story:
        raise HTTPException(status_code=404, detail="Story not found.")
    authenticated_user_id = str(request.state.auth.get("uid") or "")
    if not owner_matches(story.get("user_id"), authenticated_user_id):
        raise HTTPException(status_code=403, detail="Only the story owner can update its cast.")

    characters = normalize_story_characters(payload.characters)
    if not characters:
        raise HTTPException(status_code=400, detail="At least one character is required.")
    character_overrides = (
        normalize_story_character_overrides(payload.character_overrides)
        if payload.character_overrides is not None
        else normalize_story_character_overrides(story.get("character_overrides"))
    )
    story_cast = await build_persistent_story_cast(
        characters,
        story.get("genre"),
        character_overrides,
    )
    if not story_cast:
        raise HTTPException(
            status_code=409,
            detail="No active character image profiles are available.",
        )

    await stories_collection.update_one(
        {"_id": story_object_id},
        {
            "$set": {
                "characters": characters,
                "character_overrides": character_overrides,
                "story_cast": story_cast,
                "character_identity_locked": True,
                "updated_at": datetime.utcnow(),
            }
        },
    )
    return {
        "story_id": story_id,
        "characters": characters,
        "story_cast": story_cast,
        "character_identity_locked": True,
    }


@app.post("/api/stories/{story_id}/scenes", response_description="?숉솕 ?섏쐞 ?λ㈃ 異붽?")
async def push_scene(story_id: str, scene: SceneSchema, request: Request):
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?몄뀡 ID?낅땲??")
    await require_story_owner(story_id, request)

    scene_dict = {
        "step_number": scene.step_number,
        "content": scene.story_text,
        "audio_url": "",
        "options": [
            str(option).strip()[:300]
            for option in scene.offered_choices
            if str(option).strip()
        ][:5],
        "user_choice_key": f"choice_{scene.step_number}" if scene.choice_made else "",
        "user_choice": scene.choice_made,
        "selected_choice_emotion": scene.selected_choice_emotion,
        "story_emotion": scene.story_emotion,
        "scene_contract": (
            scene.scene_contract.model_dump(exclude_none=True)
            if scene.scene_contract
            else None
        ),
        "image_url": scene.image_url,
        "video_url": scene.video_url,
        "difficult_words": [],
        "created_at": scene.created_at or datetime.utcnow(),
    }

    update = {key: value for key, value in scene_dict.items()
              if key not in {"created_at", "image_url", "video_url", "audio_url", "options", "difficult_words"}
              and value is not None}
    if scene.choice_made is None:
        update.pop("user_choice_key", None)
    if scene.offered_choices:
        update["options"] = scene_dict["options"]
    for key in ("image_url", "video_url"):
        if scene_dict[key] is not None:
            update[key] = scene_dict[key]
    result = await stories_collection.update_one(
        {"_id": ObjectId(story_id), "scenes.step_number": scene.step_number},
        {"$set": {**{f"scenes.$.{key}": value for key, value in update.items()},
                  "updated_at": datetime.utcnow()}},
    )
    if not result.matched_count:
        result = await stories_collection.update_one(
            {"_id": ObjectId(story_id), "scenes.step_number": {"$ne": scene.step_number}},
            {"$push": {"scenes": scene_dict}, "$set": {"updated_at": datetime.utcnow()}},
        )
    if result.matched_count:
        return {"message": f"{scene.step_number}???곗씠?곌? ??λ릺?덉뒿?덈떎."}

    raise HTTPException(status_code=404, detail="?대떦 ?숉솕 ?몄뀡??李얠쓣 ???놁뒿?덈떎.")


@app.patch("/api/stories/{story_id}/scenes/{step_number}/video", response_description="Scene media URL update")
async def update_scene_media(
    story_id: str,
    step_number: int,
    video_url: str,
    request: Request,
    image_url: Optional[str] = None,
):
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="Invalid story ID.")
    await require_story_owner(story_id, request)

    update_data = {"scenes.$.video_url": video_url}
    if image_url:
        update_data["scenes.$.image_url"] = image_url

    result = await stories_collection.update_one(
        {"_id": ObjectId(story_id), "scenes.step_number": step_number},
        {"$set": {**update_data, "updated_at": datetime.utcnow()}},
    )

    if result.matched_count > 0:
        return {"message": f"Scene {step_number} media updated."}

    raise HTTPException(status_code=404, detail="Scene not found.")


async def persist_scene_media(
    story_id: str,
    step_number: int,
    scene_contract: Optional[Dict[str, Any]] = None,
    image_url: Optional[str] = None,
    video_url: Optional[str] = None,
    image_file_id: Optional[str] = None,
    video_file_id: Optional[str] = None,
    media_job_id: Optional[str] = None,
    media_status: Optional[str] = None,
    media_error: Optional[str] = None,
    expected_media_job_id: Optional[str] = None,
):
    update_data = {}
    if scene_contract:
        update_data["scenes.$.scene_contract"] = scene_contract
    if image_url:
        update_data["scenes.$.image_url"] = image_url
    if video_url:
        update_data["scenes.$.video_url"] = video_url
    if image_file_id:
        update_data["scenes.$.image_file_id"] = image_file_id
    if video_file_id:
        update_data["scenes.$.video_file_id"] = video_file_id
    if media_job_id:
        update_data["scenes.$.media_job_id"] = media_job_id
    if media_status:
        update_data["scenes.$.media_status"] = media_status
        update_data["scenes.$.media_error"] = media_error
    if not update_data:
        return False

    query: Dict[str, Any] = {
        "_id": ObjectId(story_id),
        "scenes.step_number": step_number,
    }
    if expected_media_job_id:
        query["scenes"] = {
            "$elemMatch": {
                "step_number": step_number,
                "media_job_id": expected_media_job_id,
            }
        }
        query.pop("scenes.step_number", None)

    result = await stories_collection.update_one(
        query,
        {"$set": {**update_data, "updated_at": datetime.utcnow()}},
    )
    if result.matched_count and (image_file_id or image_url):
        try:
            await enqueue_story_journey_video(story_id)
        except Exception:
            logger.exception("Could not enqueue the updated story video for %s", story_id)
    return result.matched_count > 0


async def stream_gridfs_file(file_id: str, request: Request):
    object_id = coerce_object_id(file_id)
    if object_id is None:
        raise HTTPException(status_code=400, detail="Invalid file_id.")

    r2_record = await r2_media_index_collection.find_one({"_id": object_id})
    if r2_record:
        metadata = r2_record.get("metadata") or {}
        auth = getattr(request.state, "auth", None) or {}
        if not is_admin_account_id(auth.get("account_id")):
            owner = str(metadata.get("owner_user_id") or "").strip()
            story_id = serialize_object_id(metadata.get("story_id"))
            job_id = serialize_object_id(metadata.get("job_id"))
            if owner:
                if not owner_matches(owner, authenticated_user_id(request)):
                    raise HTTPException(status_code=403, detail="Media file access denied.")
            elif story_id:
                await require_story_owner(story_id, request)
            elif job_id and ObjectId.is_valid(job_id):
                job = await load_media_job(job_id, sync_scene=False)
                await require_media_job_owner(job, request)
            else:
                raise HTTPException(status_code=403, detail="Media file access denied.")
        try:
            size = int(r2_record.get("size", -1))
            if size < 0 or size > 128 * 1024 * 1024:
                raise ValueError("Invalid R2 media size")
            data = await r2_storage.get(r2_record["key"], size)
            if len(data) != size or hashlib.sha256(data).hexdigest() != r2_record.get("sha256"):
                raise ValueError("R2 media integrity check failed")
        except Exception:
            logger.exception("R2 media retrieval failed for %s", object_id)
            raise HTTPException(status_code=503, detail="Media storage is unavailable.") from None
        return Response(content=data, media_type=metadata.get("content_type") or "application/octet-stream",
                        headers={"Cache-Control": "private, no-store"})

    try:
        grid_out = await media_files_bucket.open_download_stream(object_id)
    except NoFile:
        legacy_story = await stories_collection.find_one({"$or": [
            {"scenes": {"$elemMatch": {"image_file_id": file_id, "image_storage": "r2"}}},
            {"scenes": {"$elemMatch": {"video_file_id": file_id, "video_storage": "r2"}}},
        ]})
        if legacy_story:
            story_id = str(legacy_story["_id"])
            await require_story_owner(story_id, request)
            for scene in legacy_story.get("scenes", []):
                for kind in ("image", "video"):
                    if scene.get(f"{kind}_storage") == "r2" and str(scene.get(f"{kind}_file_id")) == file_id:
                        try:
                            limit = 10_000_000 if kind == "image" else 30_000_000
                            data = await r2_storage.get(r2_storage.object_key(story_id, kind, file_id), limit)
                        except Exception:
                            logger.exception("Existing R2 media retrieval failed for %s", object_id)
                            raise HTTPException(status_code=503, detail="Media storage is unavailable.") from None
                        content_type = "image/png" if kind == "image" else "video/mp4"
                        return Response(content=data, media_type=content_type,
                                        headers={"Cache-Control": "private, no-store"})
        raise HTTPException(status_code=404, detail="Media file not found.")

    metadata = getattr(grid_out, "metadata", None) or {}
    auth = getattr(request.state, "auth", None) or {}
    is_admin = is_admin_account_id(auth.get("account_id"))
    try:
        if not is_admin and not is_shared_character_asset(metadata):
            owner_user_id = str(metadata.get("owner_user_id") or "").strip()
            story_id = serialize_object_id(metadata.get("story_id"))
            job_id = serialize_object_id(metadata.get("job_id"))
            if owner_user_id:
                if not owner_matches(owner_user_id, authenticated_user_id(request)):
                    raise HTTPException(status_code=403, detail="Media file access denied.")
            elif story_id:
                await require_story_owner(story_id, request)
            elif job_id and ObjectId.is_valid(job_id):
                job = await load_media_job(job_id, sync_scene=False)
                await require_media_job_owner(job, request)
            else:
                raise HTTPException(status_code=403, detail="Legacy media file access denied.")
    except HTTPException:
        close = getattr(grid_out, "close", None)
        if callable(close):
            close()
        raise

    if metadata.get("storage") == "r2":
        try:
            size = int(getattr(grid_out, "length", 0))
            if size < 0 or size > 128 * 1024 * 1024:
                raise ValueError("Invalid legacy R2 media size")
            data = await r2_storage.get(
                r2_storage.legacy_media_object_key(str(object_id)),
                size,
            )
            expected_digest = metadata.get("r2_sha256") or metadata.get("sha256")
            if (
                len(data) != size
                or not expected_digest
                or hashlib.sha256(data).hexdigest() != expected_digest
            ):
                raise ValueError("Legacy R2 media integrity check failed")
        except Exception:
            logger.exception("Legacy R2 media retrieval failed for %s", object_id)
            close = getattr(grid_out, "close", None)
            if callable(close):
                close()
            raise HTTPException(status_code=503, detail="Media storage is unavailable.") from None
        close = getattr(grid_out, "close", None)
        if callable(close):
            close()
        return Response(
            content=data,
            media_type=metadata.get("content_type") or "application/octet-stream",
            headers={"Cache-Control": "private, no-store"},
        )

    content_type = (
        metadata.get("content_type")
        or getattr(grid_out, "content_type", None)
        or "application/octet-stream"
    )
    filename = getattr(grid_out, "filename", None) or str(object_id)

    async def iterator():
        try:
            while True:
                chunk = await grid_out.readchunk()
                if not chunk:
                    break
                yield chunk
        finally:
            close = getattr(grid_out, "close", None)
            if callable(close):
                close()

    headers = {
        "Content-Disposition": f'inline; filename="{filename}"',
        "Content-Length": str(getattr(grid_out, "length", 0)),
    }
    return StreamingResponse(iterator(), media_type=content_type, headers=headers)


@app.put("/api/media/characters/{character_key}")
async def upsert_character_profile(
    character_key: str,
    payload: CharacterProfileUpsertSchema,
):
    normalized_key = normalize_character_key(character_key)
    now = datetime.utcnow()
    assets = []
    for asset in payload.assets:
        asset_data = asset.model_dump()
        if not asset_data.get("image_file_id") and not asset_data.get("image_url"):
            raise HTTPException(
                status_code=400,
                detail="Each character asset needs image_file_id or image_url.",
            )
        asset_data["tags"] = sorted(
            {
                tag.strip().lower()
                for tag in asset_data.get("tags", [])
                if tag.strip()
            }
        )
        asset_data["scene_keywords"] = sorted(
            {
                keyword.strip().lower()
                for keyword in asset_data.get("scene_keywords", [])
                if keyword.strip()
            }
        )
        assets.append(asset_data)

    profile = await character_profiles_collection.find_one_and_update(
        {"character_key": normalized_key},
        {
            "$set": {
                "name": payload.name.strip(),
                "description": payload.description.strip(),
                "style_prompt": (
                    payload.style_prompt.strip() if payload.style_prompt else None
                ),
                "genres": sorted(
                    {genre.strip().lower() for genre in payload.genres if genre.strip()}
                ),
                "assets": assets,
                "active": payload.active,
                "updated_at": now,
            },
            "$setOnInsert": {
                "character_key": normalized_key,
                "created_at": now,
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return serialize_character_profile(profile)


@app.get("/api/media/characters")
async def list_character_profiles(active_only: bool = True, genre: Optional[str] = None):
    query = {"active": True} if active_only else {}
    if genre and genre.strip():
        query["genres"] = genre.strip().lower()
    profiles = await character_profiles_collection.find(query).sort(
        "updated_at", -1
    ).to_list(length=100)
    return [serialize_character_profile(profile) for profile in profiles]


@app.get("/api/media/characters/{character_key}")
async def get_character_profile(character_key: str):
    normalized_key = normalize_character_key(character_key)
    profile = await character_profiles_collection.find_one(
        {"character_key": normalized_key}
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Character profile not found.")
    return serialize_character_profile(profile)


def build_usable_visual_vocabulary_filter(**conditions: Any) -> Dict[str, Any]:
    """Build the shared Mongo filter for vocabulary usable by media generation."""
    return {
        "enabled": True,
        "usable_for_image": True,
        **conditions,
    }


def build_enabled_visual_vocabulary_filter(**conditions: Any) -> Dict[str, Any]:
    """Build a filter for enabled derived vocabulary, including non-visual terms."""
    return {
        "enabled": True,
        **conditions,
    }


def build_usable_visual_action_filter(**conditions: Any) -> Dict[str, Any]:
    """Build the shared filter for usable, classified character-action verbs."""
    return build_usable_visual_vocabulary_filter(
        pos_group="verb",
        primary_role="action",
        **conditions,
    )


@app.get("/api/media/readiness", response_description="Media preparation progress")
async def media_readiness(request: Request):
    target_asset_count = 8
    expected_characters = {
        character["character_key"]: character for character in DEFAULT_CHARACTERS
    }
    profiles = await character_profiles_collection.find(
        {"character_key": {"$in": list(expected_characters)}}
    ).to_list(length=len(expected_characters))
    profiles_by_key = {profile["character_key"]: profile for profile in profiles}

    character_statuses = []
    ready_profile_count = 0
    ready_asset_count = 0
    for character_key, expected in expected_characters.items():
        profile = profiles_by_key.get(character_key, {})
        asset_count = len(profile.get("assets", []))
        ready = bool(profile.get("active")) and asset_count >= target_asset_count
        ready_profile_count += int(ready)
        ready_asset_count += min(asset_count, target_asset_count)
        character_statuses.append(
            {
                "character_key": character_key,
                "name": profile.get("name") or expected["name"],
                "asset_count": asset_count,
                "target_asset_count": target_asset_count,
                "ready": ready,
            }
        )

    target_profile_count = len(expected_characters)
    target_total_assets = target_profile_count * target_asset_count
    target_units = target_profile_count + target_total_assets
    ready_units = ready_profile_count + ready_asset_count
    progress_percent = round((ready_units / target_units) * 100) if target_units else 100

    auth = getattr(request.state, "auth", None) or {}
    queue_owner_filter = (
        {} if is_admin_account_id(auth.get("account_id"))
        else {"owner_user_id": authenticated_user_id(request)}
    )
    pending_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "pending"}
    )
    running_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "running"}
    )
    completed_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "completed"}
    )
    partial_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "partial"}
    )
    failed_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "failed"}
    )
    visual_total = await visual_vocabulary_collection.count_documents({})
    visual_enabled = await visual_vocabulary_collection.count_documents({"enabled": True})
    visual_usable = await visual_vocabulary_collection.count_documents(
        build_usable_visual_vocabulary_filter()
    )
    visual_ambiguous = await visual_vocabulary_collection.count_documents(
        build_usable_visual_vocabulary_filter(ambiguous=True)
    )

    return {
        "status": "ok",
        "provider": await checked_media_provider_readiness(),
        "progress_percent": progress_percent,
        "profiles": {
            "ready": ready_profile_count,
            "target": target_profile_count,
        },
        "assets": {
            "ready": ready_asset_count,
            "target": target_total_assets,
        },
        "worker": {
            "running": bool(
                media_generation_worker_task
                and not media_generation_worker_task.done()
            ),
        },
        "queue": {
            "pending": pending_count,
            "running": running_count,
            "completed": completed_count,
            "partial": partial_count,
            "failed": failed_count,
        },
        "visual_vocabulary": {
            "total": visual_total,
            "enabled": visual_enabled,
            "usable_for_image": visual_usable,
            "ambiguous": visual_ambiguous,
        },
        "characters": character_statuses,
    }


@app.get(
    "/api/media/visual-vocabulary/readiness",
    response_description="Visual vocabulary derivation status",
)
async def visual_vocabulary_readiness():
    total = await visual_vocabulary_collection.count_documents({})
    enabled = await visual_vocabulary_collection.count_documents({"enabled": True})
    usable_filter = build_usable_visual_vocabulary_filter()
    usable = await visual_vocabulary_collection.count_documents(usable_filter)
    ambiguous = await visual_vocabulary_collection.count_documents(
        build_usable_visual_vocabulary_filter(ambiguous=True)
    )
    ambiguous_usable = ambiguous
    non_visual = await visual_vocabulary_collection.count_documents(
        build_enabled_visual_vocabulary_filter(primary_role="non_visual")
    )
    role_pipeline = [
        {
            "$match": {
                **usable_filter,
            }
        },
        {"$group": {"_id": "$primary_role", "count": {"$sum": 1}}},
        {"$sort": {"count": -1, "_id": 1}},
    ]
    role_counts = {
        item["_id"]: item["count"]
        async for item in visual_vocabulary_collection.aggregate(role_pipeline)
    }
    source_verbs = await fit_vocabulary_collection.count_documents(
        {
            "$or": [
                {"pos_group": "동사"},
                {"part_of_speech": "동사"},
            ]
        }
    )
    visualized_verbs = await visual_vocabulary_collection.count_documents(
        build_usable_visual_vocabulary_filter(pos_group="verb")
    )
    character_action_verbs = await visual_vocabulary_collection.count_documents(
        build_usable_visual_action_filter(
            **{"$or": [
                {"action_tags.0": {"$exists": True}},
                {
                    "action_semantics.animation_action": {
                        "$exists": True,
                        "$ne": "idle",
                    }
                },
            ]},
        )
    )
    solo_action_verbs = await visual_vocabulary_collection.count_documents(
        build_usable_visual_action_filter(solo_action=True)
    )
    action_tag_pipeline = [
        {
            "$match": {
                **build_usable_visual_vocabulary_filter(
                    pos_group="verb",
                ),
                "action_tags.0": {"$exists": True},
            }
        },
        {"$unwind": "$action_tags"},
        {"$group": {"_id": "$action_tags", "count": {"$sum": 1}}},
        {"$sort": {"count": -1, "_id": 1}},
    ]
    action_tag_counts = {
        item["_id"]: item["count"]
        async for item in visual_vocabulary_collection.aggregate(
            action_tag_pipeline
        )
    }
    motion_mode_pipeline = [
        {
            "$match": {
                **build_usable_visual_vocabulary_filter(
                    pos_group="verb",
                ),
                "action_semantics.motion_mode": {"$exists": True},
            }
        },
        {
            "$group": {
                "_id": "$action_semantics.motion_mode",
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"count": -1, "_id": 1}},
    ]
    motion_mode_counts = {
        item["_id"]: item["count"]
        async for item in visual_vocabulary_collection.aggregate(
            motion_mode_pipeline
        )
    }
    partner_required_verbs = await visual_vocabulary_collection.count_documents(
        build_usable_visual_action_filter(
            **{"action_semantics.requires_partner": True},
        )
    )
    object_required_verbs = await visual_vocabulary_collection.count_documents(
        build_usable_visual_action_filter(
            **{"action_semantics.requires_object": True},
        )
    )
    target_required_verbs = await visual_vocabulary_collection.count_documents(
        build_usable_visual_action_filter(
            **{"action_semantics.requires_target": True},
        )
    )
    semantic_feature_counts = {
        "background_words": await visual_vocabulary_collection.count_documents(
            build_usable_visual_vocabulary_filter(
                **{"background_keys.0": {"$exists": True}}
            )
        ),
        "prop_words": await visual_vocabulary_collection.count_documents(
            build_usable_visual_vocabulary_filter(
                **{"prop_tags.0": {"$exists": True}}
            )
        ),
        "emotion_words": await visual_vocabulary_collection.count_documents(
            build_usable_visual_vocabulary_filter(
                **{"emotion_tags.0": {"$exists": True}}
            )
        ),
        "environment_words": await visual_vocabulary_collection.count_documents(
            build_usable_visual_vocabulary_filter(
                **{"effect_tags.0": {"$exists": True}}
            )
        ),
        "motion_modifier_words": await visual_vocabulary_collection.count_documents(
            build_usable_visual_vocabulary_filter(
                **{"motion_modifier_tags.0": {"$exists": True}}
            )
        ),
    }
    return {
        "status": "ok",
        "total": total,
        "enabled": enabled,
        "usable_for_image": usable,
        "not_yet_usable": max(0, enabled - usable),
        "non_visual": non_visual,
        "ambiguous": ambiguous,
        "ambiguous_usable": ambiguous_usable,
        "roles": role_counts,
        "semantic_features": semantic_feature_counts,
        "verbs": {
            "source": source_verbs,
            "visualized": visualized_verbs,
            "character_actions": character_action_verbs,
            "solo_actions": solo_action_verbs,
            "coverage_percent": round(
                visualized_verbs * 100 / max(source_verbs, 1),
                1,
            ),
            "action_tags": action_tag_counts,
            "motion_modes": motion_mode_counts,
            "partner_required": partner_required_verbs,
            "object_required": object_required_verbs,
            "target_required": target_required_verbs,
        },
    }


@app.get("/api/media/files/{file_id}", response_description="Serve stored media file")
async def get_media_file(file_id: str, request: Request):
    return await stream_gridfs_file(file_id, request)


@app.get("/api/media/images/{file_id}", response_description="Serve stored generated image")
async def get_media_image(file_id: str, request: Request):
    return await stream_gridfs_file(file_id, request)


@app.get("/api/media/videos/{file_id}", response_description="Serve stored generated video")
async def get_media_video(file_id: str, request: Request):
    return await stream_gridfs_file(file_id, request)


@app.get("/api/stories/{story_id}/journey-video")
async def get_existing_journey_video(story_id: str, request: Request):
    story = await require_story_owner(story_id, request)
    file_id = str(story.get("assembled_video_file_id") or "")
    if not ObjectId.is_valid(file_id):
        raise HTTPException(status_code=404, detail="완성된 동화 영상이 없어요.")
    if story.get("assembled_video_storage") != "r2":
        return await stream_gridfs_file(file_id, request)
    try:
        data = await r2_storage.get(r2_storage.object_key(story_id, "journey", file_id), 30_000_000)
    except Exception:
        logger.exception("Existing R2 journey retrieval failed")
        raise HTTPException(status_code=503, detail="완성 영상을 불러오지 못했어요.") from None
    return Response(content=data, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})


@app.get("/api/stories/{story_id}/journey-video/status")
async def get_journey_video_status(story_id: str, request: Request):
    story = await require_story_owner(story_id, request)
    return {
        "story_id": story_id,
        "status": story.get("assembled_video_status") or (
            "completed" if story.get("assembled_video_url") else None
        ),
        "video_url": story.get("assembled_video_url"),
        "error": story.get("assembled_video_error"),
        "attempts": int(story.get("assembled_video_attempts") or 0),
    }


@app.post("/api/stories/{story_id}/journey-video/retry")
async def retry_journey_video(story_id: str, request: Request):
    await require_story_owner(story_id, request)
    result = await enqueue_story_journey_video(story_id, manual_retry=True)
    if result.get("status") == "not_completed":
        raise HTTPException(status_code=409, detail="동화를 완성한 후 영상을 만들 수 있어요.")
    return {
        "story_id": story_id,
        "status": result.get("status"),
        "video_url": result.get("video_url"),
        "error": result.get("error"),
    }


@app.post("/api/stories/{story_id}/journey-video")
async def assemble_journey_video(story_id: str, request: Request):
    story = await require_story_owner(story_id, request)
    scenes = story.get("scenes") or []
    if not (story.get("completed") or story.get("status") == "completed" or story.get("generation_status") == "completed"):
        raise HTTPException(status_code=409, detail="동화를 완성한 후 영상을 만들 수 있어요.")
    ids = []
    for scene in scenes:
        file_id = str(scene.get("video_file_id") or "")
        if not ObjectId.is_valid(file_id):
            match = re.search(r"/api/media/videos/([0-9a-fA-F]{24})", str(scene.get("video_url") or ""))
            file_id = match.group(1) if match else ""
        if file_id:
            ids.append(file_id)
    if not ids:
        raise HTTPException(status_code=409, detail="먼저 장면 영상을 만들어 주세요.")
    if len(ids) > 20:
        raise HTTPException(status_code=400, detail="장면 영상은 최대 20개까지 연결할 수 있어요.")
    fingerprint = hashlib.sha256("|".join(ids).encode()).hexdigest()
    if story.get("assembled_video_url") and story.get("assembled_video_fingerprint") == fingerprint:
        return {"video_url": story["assembled_video_url"]}
    clips = []
    total_size = 0
    for file_id in ids:
        response = await stream_gridfs_file(file_id, request)
        if isinstance(response, StreamingResponse):
            parts = []
            async for chunk in response.body_iterator:
                total_size += len(chunk)
                if total_size > 150_000_000:
                    raise HTTPException(status_code=413, detail="장면 영상의 전체 크기가 너무 커요.")
                parts.append(chunk)
            data = b"".join(parts)
        else:
            data = response.body
            total_size += len(data)
        if len(data) > 30_000_000 or total_size > 150_000_000:
            raise HTTPException(status_code=413, detail="장면 영상이 너무 커요.")
        clips.append(data)
    try:
        video = await asyncio.to_thread(assemble_scene_videos, clips)
    except Exception as error:
        logger.warning("Journey video assembly failed: %s", type(error).__name__)
        raise HTTPException(status_code=503, detail="동화 영상을 이어 붙이지 못했어요.") from error
    saved = await upload_generated_media_file(content=video, content_type="video/mp4", media_kind="video",
        story_id=story_id, owner_user_id=authenticated_user_id(request), provider="journey-assembly")
    url = f"/api/stories/{story_id}/journey-video?v={saved['file_id']}"
    result = await stories_collection.update_one({"_id": story["_id"], "scenes": scenes}, {"$set": {
        "assembled_video_file_id": saved["file_id"], "assembled_video_url": url,
        "assembled_video_storage": "indexed", "assembled_video_fingerprint": fingerprint,
        "assembled_video_status": "completed", "assembled_video_error": None,
        "assembled_video_completed_at": datetime.utcnow(), "assembled_video_updated_at": datetime.utcnow()}})
    if not result.matched_count:
        object_id = ObjectId(saved["file_id"])
        record = await r2_media_index_collection.find_one({"_id": object_id})
        if record:
            await r2_storage.delete(record["key"])
            await r2_media_index_collection.delete_one({"_id": object_id})
        else:
            await media_files_bucket.delete(object_id)
        raise HTTPException(status_code=409, detail="장면이 변경됐어요. 다시 시도해 주세요.")
    return {"video_url": url}


@app.get("/api/media/health", response_description="Media queue health")
async def media_health(request: Request):
    provider_config = await checked_media_provider_readiness()
    integrated = provider_config["mode"] == "integrated_server"
    nvidia_api = provider_config["mode"] == "nvidia_build_api"
    if integrated or (nvidia_api and cosmos_selected()):
        video_status = await checked_video_provider_readiness()
        provider_config["video"] = video_status
        provider_config["video_provider"] = video_status["provider"]
        provider_config["video_model"] = video_status["model"]
        provider_config["video_supported"] = True
        provider_config["video_requires_external_api"] = True
        if integrated:
            provider_config["provider"] = "integrated-server"
    auth = getattr(request.state, "auth", None) or {}
    queue_owner_filter = (
        {} if is_admin_account_id(auth.get("account_id"))
        else {"owner_user_id": authenticated_user_id(request)}
    )
    pending_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "pending"}
    )
    running_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "running"}
    )
    failed_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "failed"}
    )
    completed_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "completed"}
    )
    partial_count = await media_jobs_collection.count_documents(
        {**queue_owner_filter, "status": "partial"}
    )

    return {
        "status": "ok",
        "mode": provider_config["mode"],
        "provider": provider_config,
        "worker": {
            "id": MEDIA_GENERATION_WORKER_ID,
            "running": bool(media_generation_worker_task and not media_generation_worker_task.done()),
            "stale_seconds": MEDIA_JOB_STALE_SECONDS,
        },
        "journey_video_worker": {
            "running": bool(journey_video_worker_task and not journey_video_worker_task.done()),
            "interval_seconds": JOURNEY_VIDEO_WORKER_INTERVAL_SECONDS,
            "max_attempts": JOURNEY_VIDEO_MAX_ATTEMPTS,
            "stale_seconds": JOURNEY_VIDEO_STALE_SECONDS,
        },
        "queue": {
            "pending": pending_count,
            "running": running_count,
            "completed": completed_count,
            "partial": partial_count,
            "failed": failed_count,
            "sync_loop": bool(media_job_sync_task and not media_job_sync_task.done()),
        },
    }


@app.post("/api/media/jobs", status_code=202)
async def create_media_job(payload: MediaGenerationWithStorySchema, request: Request):
    owner_user_id = authenticated_user_id(request)
    story_id, step_number = normalize_media_story_target(
        payload.story_id,
        payload.step_number,
        require_positive_step=True,
    )
    if story_id is not None and step_number is not None:
        await require_story_owner(story_id, request)
        await ensure_story_scene_exists(story_id, step_number)
    await ensure_active_character_profile(payload.character_key)
    await ensure_story_character_profile(story_id, payload.character_key)

    return await enqueue_media_job(
        payload,
        story_id=story_id,
        step_number=step_number,
        owner_user_id=owner_user_id,
    )


@app.post("/api/stories/{story_id}/scenes/{step_number}/media/jobs", status_code=202)
async def create_scene_media_job(
    story_id: str,
    step_number: int,
    payload: MediaGenerationSchema,
    request: Request,
):
    owner_user_id = authenticated_user_id(request)
    story_id, step_number = normalize_media_story_target(
        story_id,
        step_number,
        require_positive_step=True,
    )
    await require_story_owner(story_id, request)
    await ensure_story_scene_exists(story_id, step_number)
    await ensure_active_character_profile(payload.character_key)
    await ensure_story_character_profile(story_id, payload.character_key)

    job_payload = MediaGenerationWithStorySchema(
        story_text=payload.story_text,
        genre=payload.genre,
        age=payload.age,
        character_key=payload.character_key,
        scene_contract=payload.scene_contract,
        include_video=payload.include_video,
        force_regenerate=payload.force_regenerate,
        width=payload.width,
        height=payload.height,
        flux_steps=payload.flux_steps,
        video_width=payload.video_width,
        video_height=payload.video_height,
        num_frames=payload.num_frames,
        video_steps=payload.video_steps,
        frame_rate=payload.frame_rate,
        video_timeout=payload.video_timeout,
        story_id=story_id,
        step_number=step_number,
    )
    return await enqueue_media_job(
        job_payload,
        story_id=story_id,
        step_number=step_number,
        owner_user_id=owner_user_id,
    )


@app.get("/api/media/jobs/{job_id}")
async def get_media_job(job_id: str, request: Request):
    job = await load_media_job(job_id)
    await require_media_job_owner(job, request)
    return serialize_media_job_document(job)


@app.post("/api/media/generate", response_description="Generate fairytale scene media")
async def generate_media(payload: MediaGenerationWithStorySchema, request: Request):
    owner_user_id = authenticated_user_id(request)
    story_id, step_number = normalize_media_story_target(
        payload.story_id,
        payload.step_number,
        require_positive_step=True,
    )
    if story_id is not None and step_number is not None:
        await require_story_owner(story_id, request)
        await ensure_story_scene_exists(story_id, step_number)
    await ensure_active_character_profile(payload.character_key)
    await ensure_story_character_profile(story_id, payload.character_key)

    try:
        return await execute_media_generation(
            story_text=payload.story_text,
            story_id=story_id,
            step_number=step_number,
            genre=payload.genre,
            age=payload.age,
            character_key=payload.character_key,
            scene_contract=(
                payload.scene_contract.model_dump(exclude_none=True)
                if payload.scene_contract
                else None
            ),
            include_video=payload.include_video,
            width=payload.width,
            height=payload.height,
            flux_steps=payload.flux_steps,
            video_width=payload.video_width,
            video_height=payload.video_height,
            num_frames=payload.num_frames,
            video_steps=payload.video_steps,
            frame_rate=payload.frame_rate,
            owner_user_id=owner_user_id,
        )
    except HfMediaError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Media generation failed: {e}")


@app.post(
    "/api/stories/{story_id}/scenes/{step_number}/media/generate",
    response_description="Generate and save fairytale scene media",
)
async def generate_and_store_scene_media(
    story_id: str,
    step_number: int,
    payload: MediaGenerationSchema,
    request: Request,
):
    owner_user_id = authenticated_user_id(request)
    story_id, step_number = normalize_media_story_target(
        story_id,
        step_number,
        require_positive_step=True,
    )
    await require_story_owner(story_id, request)
    await ensure_story_scene_exists(story_id, step_number)
    await ensure_active_character_profile(payload.character_key)
    await ensure_story_character_profile(story_id, payload.character_key)

    try:
        media = await execute_media_generation(
            story_text=payload.story_text,
            story_id=story_id,
            step_number=step_number,
            genre=payload.genre,
            age=payload.age,
            character_key=payload.character_key,
            scene_contract=(
                payload.scene_contract.model_dump(exclude_none=True)
                if payload.scene_contract
                else None
            ),
            include_video=payload.include_video,
            width=payload.width,
            height=payload.height,
            flux_steps=payload.flux_steps,
            video_width=payload.video_width,
            video_height=payload.video_height,
            num_frames=payload.num_frames,
            video_steps=payload.video_steps,
            frame_rate=payload.frame_rate,
            owner_user_id=owner_user_id,
        )
    except HfMediaError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Media generation failed: {e}")

    if not media.get("saved"):
        raise HTTPException(status_code=404, detail="Generated media could not be saved to the scene.")
    return media

@app.delete("/api/stories/{story_id}", response_description="?숉솕 ??젣")
async def delete_story(story_id: str, owner: OwnerActionSchema, request: Request):
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?숉솕 ID?낅땲??")

    story_object_id = ObjectId(story_id)
    story = await stories_collection.find_one({"_id": story_object_id})
    if not story:
        raise HTTPException(status_code=404, detail="?숉솕瑜?李얠쓣 ???놁뒿?덈떎.")
    await require_story_owner(story_id, request)

    if owner.user_id:
        if not ObjectId.is_valid(owner.user_id):
            raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")
        if not owner_matches(story.get("user_id"), owner.user_id):
            raise HTTPException(status_code=403, detail="???숉솕留???젣?????덉뒿?덈떎.")

    await stories_collection.delete_one({"_id": story_object_id})
    await vocabularies_collection.delete_many(
        {"origin_story_id": {"$in": [story_id, story_object_id]}},
    )
    await community_posts_collection.update_many(
        {"story_id": {"$in": [story_id, story_object_id]}},
        {"$unset": {"story_id": ""}},
    )
    return {"message": "?숉솕? ?곌껐 ?⑥뼱?μ씠 ??젣?섏뿀?듬땲??", "story_id": story_id}


@app.patch("/api/stories/{story_id}", response_description="?숉솕 硫뷀??곗씠???섏젙")
async def update_story(story_id: str, update: StoryUpdateSchema, request: Request):
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?숉솕 ID?낅땲??")

    story_object_id = ObjectId(story_id)
    story = await stories_collection.find_one({"_id": story_object_id})
    if not story:
        raise HTTPException(status_code=404, detail="?숉솕瑜?李얠쓣 ???놁뒿?덈떎.")
    await require_story_owner(story_id, request)

    if update.user_id:
        if not ObjectId.is_valid(update.user_id):
            raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")
        if not owner_matches(story.get("user_id"), update.user_id):
            raise HTTPException(status_code=403, detail="???숉솕留??섏젙?????덉뒿?덈떎.")

    update_fields = {}
    if update.title is not None:
        title = update.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="?쒕ぉ? 鍮꾩썙?????놁뒿?덈떎.")
        update_fields["title"] = title
        update_fields["generation_meta.prompt_inputs.title"] = title
        update_fields["updated_at"] = datetime.utcnow()

    if not update_fields:
        return serialize_story(story)

    await stories_collection.update_one(
        {"_id": story_object_id},
        {"$set": update_fields},
    )
    updated = await stories_collection.find_one({"_id": story_object_id})
    if not updated:
        raise HTTPException(status_code=404, detail="?숉솕瑜?李얠쓣 ???놁뒿?덈떎.")
    return serialize_story(updated)


@app.post("/api/vocabularies/add", response_description="紐⑤Ⅴ???⑥뼱 異붽?")
async def add_vocabulary(vocab: VocabularySchema, request: Request):
    if not ObjectId.is_valid(vocab.user_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")
    if not ObjectId.is_valid(vocab.origin_story_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?숉솕 ID?낅땲??")
    user_id = authenticated_user_id(request)
    if vocab.user_id != user_id:
        raise HTTPException(status_code=403, detail="본인 단어장에만 단어를 저장할 수 있습니다.")
    await require_story_owner(vocab.origin_story_id, request)

    now = vocab.created_at or datetime.utcnow()
    meaning = vocab.definition or vocab.easy
    vocab_dict = {
        "user_id": vocab.user_id,
        "word": vocab.hard,
        "meaning": meaning,
        "progress_rate": 0,
        "origin_story_title": vocab.source_story_title,
        "origin_story_id": vocab.origin_story_id,
        "origin_scene_number": 0,
        "review_count": 0,
        "saved_at": now,
        "last_reviewed_at": None,
        "source_collection": "vocabularies",
        "is_mastered": False,
        "next_review_at": None,
        "review_stage": "new",
        "schema_version": 1,
    }

    result = await vocabularies_collection.update_one(
        {"user_id": vocab.user_id, "word": vocab.hard},
        {"$setOnInsert": vocab_dict},
        upsert=True,
    )
    saved = await vocabularies_collection.find_one(
        {"user_id": vocab.user_id, "word": vocab.hard},
    )
    if saved:
        return {
            "message": "?⑥뼱媛 ?깃났?곸쑝濡??곗씠?곕쿋?댁뒪 ?⑥뼱?μ뿉 ?깅줉?섏뿀?듬땲??",
            "id": str(saved["_id"]),
            "created": bool(result.upserted_id),
        }

    raise HTTPException(status_code=500, detail="?⑥뼱 ?곸옱 ?ㅽ뙣")


@app.get("/api/users/{user_id}/vocabularies", response_description="?ъ슜???⑥뼱??議고쉶")
async def list_user_vocabularies(user_id: str):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")

    vocabularies = await vocabularies_collection.find(
        {"user_id": user_id_filter(user_id)},
    ).to_list(length=1000)
    vocabularies.sort(
        key=lambda item: serialize_datetime(item.get("saved_at") or item.get("created_at")),
        reverse=True,
    )

    return {"vocabularies": [serialize_vocabulary(vocab) for vocab in vocabularies]}


@app.delete("/api/vocabularies/{vocab_id}", response_description="?⑥뼱????ぉ ??젣")
async def delete_vocabulary(
    vocab_id: str,
    request: Request,
    owner: OwnerActionSchema,
):
    if not ObjectId.is_valid(vocab_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?⑥뼱 ID?낅땲??")

    vocab_object_id = ObjectId(vocab_id)
    vocab = await vocabularies_collection.find_one({"_id": vocab_object_id})
    if not vocab:
        raise HTTPException(status_code=404, detail="?⑥뼱瑜?李얠쓣 ???놁뒿?덈떎.")

    if not owner_matches(vocab.get("user_id"), authenticated_user_id(request)):
        raise HTTPException(status_code=403, detail="본인 단어만 삭제할 수 있습니다.")

    await vocabularies_collection.delete_one({"_id": vocab_object_id})
    return {"message": "?⑥뼱媛 ??젣?섏뿀?듬땲??", "vocab_id": vocab_id}


def serialize_comment(comment: dict):
    is_hidden = bool(comment.get("is_hidden", False))
    return {
        "id": str(comment.get("_id", "")),
        "author_name": comment.get("author_name", "?숉솕 移쒓뎄"),
        "author_account_id": comment.get("author_account_id"),
        "author_profile_image_url": comment.get("author_profile_image_url"),
        "content": (
            "관리자에 의해 숨겨진 댓글입니다."
            if is_hidden
            else comment.get("content", "")
        ),
        "created_at": serialize_datetime(comment.get("created_at")),
        "moderation_status": comment.get("moderation_status", "visible"),
        "report_count": int(comment.get("report_count", 0) or 0),
    }


def serialize_post(post: dict, *, is_scrapped: bool = False):
    comments = post.get("comments", [])
    sorted_comments = sorted(
        comments,
        key=lambda item: serialize_datetime(item.get("created_at")),
    )
    return {
        "id": str(post["_id"]),
        "author_name": post.get("author_name", "?숉솕 移쒓뎄"),
        "author_account_id": post.get("author_account_id"),
        "author_profile_image_url": post.get("author_profile_image_url"),
        "story_id": str(post["story_id"]) if post.get("story_id") else None,
        "genre": post.get("genre", "?숉솕"),
        "title": post.get("title", "?쒕ぉ ?녿뒗 ?숉솕"),
        "preview": post.get("preview", ""),
        "full_text": post.get("full_text", ""),
        "story_emoji": post.get("story_emoji", "?뱰"),
        "created_at": serialize_datetime(post.get("created_at")),
        "view_count": post.get("view_count", 0),
        "like_count": post.get("like_count", post.get("likes", 0)),
        "liked_by": post.get("liked_by", []),
        "is_scrapped": is_scrapped,
        "comments": [serialize_comment(comment) for comment in sorted_comments],
    }


async def find_user_by_public_id(public_id: str) -> Optional[dict]:
    normalized = (public_id or "").strip()
    if not normalized:
        return None
    user = await users_collection.find_one({"account_id": normalized})
    if user:
        return user
    if ObjectId.is_valid(normalized):
        return await users_collection.find_one({"_id": ObjectId(normalized)})
    return None


def serialize_public_user(user: dict, *, is_me: bool = False) -> dict:
    return {
        "id": str(user.get("_id", "")),
        "user_id": user.get("account_id") or str(user.get("_id", "")),
        "account_id": user.get("account_id"),
        "nickname": user.get("nickname") or "동화 친구",
        "bio": user.get("bio") or "",
        "profile_image_url": user.get("profile_image_url"),
        "profileImageUrl": user.get("profile_image_url"),
        "provider": user.get("provider", "local"),
        "is_me": is_me,
    }


def serialize_direct_message(message: dict, *, current_account_id: str) -> dict:
    return {
        "id": str(message.get("_id", "")),
        "sender_id": message.get("sender_id"),
        "sender_name": message.get("sender_name") or "동화 친구",
        "sender_profile_image_url": message.get("sender_profile_image_url"),
        "receiver_id": message.get("receiver_id"),
        "receiver_name": message.get("receiver_name") or "동화 친구",
        "content": message.get("content", ""),
        "is_read": bool(message.get("is_read", False)),
        "read_at": serialize_optional_datetime(message.get("read_at")),
        "reply_to": str(message["reply_to"]) if message.get("reply_to") else None,
        "created_at": serialize_optional_datetime(message.get("created_at")),
        "is_mine": message.get("sender_id") == current_account_id,
    }


@app.get("/api/auth/naver/config")
async def create_naver_oauth_state():
    client_id = os.getenv("NAVER_CLIENT_ID", "").strip()
    redirect_uri = os.getenv("NAVER_REDIRECT_URI", "").strip()
    if not client_id or not redirect_uri:
        raise HTTPException(status_code=503, detail="네이버 로그인 환경값이 설정되지 않았습니다.")
    state = secrets.token_urlsafe(32)
    expires_at = datetime.utcnow() + timedelta(minutes=10)
    await naver_oauth_states_collection.insert_one({"state": state, "expires_at": expires_at})
    authorization_url = "https://nid.naver.com/oauth2.0/authorize?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
    })
    return {"authorization_url": authorization_url}


@app.post("/api/auth/naver")
async def login_with_naver(payload: NaverLoginSchema):
    client_id = os.getenv("NAVER_CLIENT_ID", "").strip()
    client_secret = os.getenv("NAVER_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv("NAVER_REDIRECT_URI", "").strip()
    if not client_id or not client_secret or not redirect_uri:
        raise HTTPException(status_code=503, detail="네이버 로그인 환경값이 설정되지 않았습니다.")
    state = await naver_oauth_states_collection.find_one_and_delete({
        "state": payload.state,
        "expires_at": {"$gt": datetime.utcnow()},
    })
    if not state:
        raise HTTPException(status_code=400, detail="네이버 로그인 인증이 만료되었거나 유효하지 않습니다. 다시 시도해 주세요.")

    async with httpx.AsyncClient(timeout=15) as client:
        token_response = await client.post(
            "https://nid.naver.com/oauth2.0/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": payload.code,
                "state": payload.state,
            },
        )
        if token_response.status_code != 200:
            raise HTTPException(status_code=401, detail="네이버 인증 코드를 확인하지 못했습니다.")
        access_token = token_response.json().get("access_token")
        if not access_token:
            raise HTTPException(status_code=401, detail="네이버 인증 토큰이 응답에 없습니다.")
        profile_response = await client.get(
            "https://openapi.naver.com/v1/nid/me",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if profile_response.status_code != 200:
            raise HTTPException(status_code=401, detail="네이버 사용자 정보를 확인하지 못했습니다.")
    profile = (profile_response.json().get("response") or {})
    provider_id = str(profile.get("id") or "").strip()
    if not provider_id:
        raise HTTPException(status_code=401, detail="네이버 계정 식별 정보가 없습니다.")

    user = await users_collection.find_one({"provider": "naver", "provider_id": provider_id})
    if not user:
        user = await users_collection.find_one({"provider": "naver", "account_id": provider_id})
    now = datetime.utcnow()
    nickname = str(profile.get("nickname") or profile.get("name") or "네이버 사용자").strip()[:80]
    email = normalize_email(profile.get("email"))
    if user and user.get("account_status") in {"banned", "deleted"}:
        raise HTTPException(status_code=403, detail="현재 사용할 수 없는 계정입니다.")
    if not user:
        user_data = {
            "account_id": f"naver_{provider_id}",
            "provider": "naver",
            "provider_id": provider_id,
            "social_info": {"provider": "naver", "social_id": provider_id},
            "nickname": nickname,
            "email": email,
            "password": None,
            "bio": "",
            "created_at": now,
            "last_login": now,
            "account_status": "active",
            "warning_count": 0,
            "report_count": 0,
            "schema_version": 2,
        }
        result = await users_collection.insert_one(user_data)
        user = {**user_data, "_id": result.inserted_id}
    else:
        await users_collection.update_one(
            {"_id": user["_id"]},
            {"$set": {"last_login": now, "nickname": nickname, "email": email}},
        )
        user = {**user, "last_login": now, "nickname": nickname, "email": email}
    return {
        **serialize_public_user(user),
        "message": "네이버 로그인에 성공했습니다.",
        "access_token": issue_access_token(user),
        "token_type": "bearer",
        "email": user.get("email"),
        "phone": user.get("phone"),
        "address": user.get("address"),
    }


@app.get("/api/users/me")
async def get_my_profile(request: Request):
    user = await authenticated_user_profile(request)
    return serialize_public_user(user, is_me=True)


@app.patch("/api/users/me")
async def update_my_profile(payload: UserUpdateSchema, request: Request):
    user = await authenticated_user_profile(request)
    changes = payload.model_dump(exclude_unset=True)
    verification_token = changes.pop("email_verification_token", None)
    if "nickname" in changes:
        nickname = str(changes["nickname"] or "").strip()
        if not nickname or len(nickname) > 80:
            raise HTTPException(status_code=400, detail="닉네임은 1~80자로 입력해 주세요.")
        changes["nickname"] = nickname
    if "bio" in changes:
        changes["bio"] = str(changes["bio"] or "").strip()[:300]
    if "email" in changes:
        changes["email"] = normalize_email(changes["email"])
        if changes["email"] != normalize_email(user.get("email")):
            await consume_email_verification_token(changes["email"], verification_token)
    if changes:
        changes["updated_at"] = datetime.utcnow()
        await users_collection.update_one({"_id": user["_id"]}, {"$set": changes})
        user.update(changes)
    return serialize_public_user(user, is_me=True)


@app.post("/api/users/me/image")
async def upload_my_profile_image(
    request: Request,
    profile_image: UploadFile = File(...),
):
    user = await authenticated_user_profile(request)
    content_type = (profile_image.content_type or "").split(";")[0].lower()
    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(status_code=415, detail="JPG, PNG, WEBP 이미지 파일만 올릴 수 있습니다.")
    content = await profile_image.read(5 * 1024 * 1024 + 1)
    if not content or len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="프로필 이미지는 5MB 이하로 올려 주세요.")
    saved = await upload_generated_media_file(
        content=content,
        content_type=content_type,
        media_kind="profile",
        owner_user_id=str(user["_id"]),
        provider="user-upload",
        extra_metadata={"profile_user_id": str(user["_id"])},
    )
    await users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": {"profile_image_url": saved["url"], "updated_at": datetime.utcnow()}},
    )
    account_id = str(user.get("account_id") or "")
    if account_id:
        await community_posts_collection.update_many(
            {"author_account_id": account_id},
            {"$set": {"author_profile_image_url": saved["url"]}},
        )
    return {"profile_image_url": saved["url"], "profileImageUrl": saved["url"]}


@app.get("/api/users/{user_id}/profile")
async def get_public_profile(user_id: str, request: Request):
    user = await find_user_by_public_id(user_id)
    if not user or user.get("account_status") == "deleted":
        raise HTTPException(status_code=404, detail="프로필을 찾을 수 없습니다.")
    account_id = str(user.get("account_id") or "")
    posts = await community_posts_collection.find({
        "author_account_id": account_id,
        "is_hidden": {"$ne": True},
    }, {"story_id": 1, "like_count": 1, "likes": 1}).to_list(length=500)
    public_story_ids = {str(post.get("story_id")) for post in posts if post.get("story_id")}
    my_account_id = str((getattr(request.state, "auth", None) or {}).get("account_id") or "")
    return {
        **serialize_public_user(user, is_me=bool(my_account_id and my_account_id == account_id)),
        "public_post_count": len(posts),
        "public_story_count": len(public_story_ids) if public_story_ids else len(posts),
        "like_count": sum(int(post.get("like_count", post.get("likes", 0)) or 0) for post in posts),
    }


@app.post("/api/community/posts/{post_id}/scrap")
async def toggle_post_scrap(post_id: str, request: Request):
    post_object_id = require_object_id(post_id, "post_id")
    account_id = authenticated_account_id(request)
    post = await community_posts_collection.find_one({"_id": post_object_id, "is_hidden": {"$ne": True}})
    if not post:
        raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")
    existing = await post_scraps_collection.find_one({"user_id": account_id, "post_id": post_object_id})
    if existing:
        await post_scraps_collection.delete_one({"_id": existing["_id"]})
        is_scrapped = False
    else:
        try:
            await post_scraps_collection.insert_one({
                "user_id": account_id,
                "post_id": post_object_id,
                "created_at": datetime.utcnow(),
            })
            is_scrapped = True
        except DuplicateKeyError:
            is_scrapped = True
    return {"is_scrapped": is_scrapped, "post_id": post_id}


@app.get("/api/users/me/scraps")
async def list_my_scraps(request: Request):
    account_id = authenticated_account_id(request)
    scraps = await post_scraps_collection.find({"user_id": account_id}).sort("created_at", -1).to_list(length=500)
    post_ids = [scrap.get("post_id") for scrap in scraps if scrap.get("post_id")]
    posts = await community_posts_collection.find({
        "_id": {"$in": post_ids},
        "is_hidden": {"$ne": True},
    }).to_list(length=len(post_ids))
    posts_by_id = {str(post["_id"]): post for post in posts}
    items = [
        serialize_post(posts_by_id[str(scrap["post_id"])], is_scrapped=True)
        for scrap in scraps
        if str(scrap.get("post_id")) in posts_by_id
    ]
    return {"posts": items}


@app.get("/api/users/me/inbox")
async def get_my_inbox(request: Request, limit: int = 100):
    user = await authenticated_user_profile(request)
    account_id = str(user.get("account_id") or "")
    user_id = str(user.get("_id"))
    bounded_limit = max(1, min(int(limit), 200))
    notices = await notices_collection.find({"is_published": True}).sort(
        [("is_pinned", -1), ("published_at", -1), ("created_at", -1)]
    ).to_list(length=bounded_limit)
    seen_at = user.get("warnings_seen_at")
    items = []
    for notice in notices:
        target = notice.get("target", "all")
        target_users = notice.get("target_users") or notice.get("target_user_ids") or notice.get("user_ids") or []
        if target not in {None, "", "all"} and account_id not in target_users and user_id not in target_users:
            continue
        items.append({"type": "notice", **serialize_notice(notice), "is_read": True})
    user_ids = [user["_id"], user_id]
    warnings = await user_warnings_collection.find({
        "user_id": {"$in": user_ids},
        "status": {"$in": ["active", "notice", "caution", "final"]},
    }).sort("created_at", -1).to_list(length=bounded_limit)
    for warning in warnings:
        created_at = warning.get("created_at")
        warning_payload = serialize_warning(warning)
        warning_payload["created_at"] = serialize_optional_datetime(created_at)
        warning_payload["expires_at"] = serialize_optional_datetime(warning.get("expires_at"))
        warning_payload["resolved_at"] = serialize_optional_datetime(warning.get("resolved_at"))
        items.append({
            "type": "warning",
            **warning_payload,
            "title": "계정 안내",
            "content": warning.get("reason", "계정 관련 안내가 도착했어요."),
            "is_read": bool(seen_at and created_at and created_at <= seen_at),
        })
    items.sort(key=lambda item: (not (item["type"] == "warning" and not item["is_read"]), item.get("created_at") or ""), reverse=False)
    items = items[:bounded_limit]
    return {
        "items": items,
        "unread_warning_count": sum(1 for item in items if item["type"] == "warning" and not item["is_read"]),
    }


@app.post("/api/users/me/inbox/read")
async def mark_my_inbox_read(request: Request):
    user = await authenticated_user_profile(request)
    now = datetime.utcnow()
    await users_collection.update_one({"_id": user["_id"]}, {"$set": {"warnings_seen_at": now}})
    return {"success": True, "read_at": serialize_optional_datetime(now)}


@app.post("/api/messages")
async def send_direct_message(payload: DirectMessageCreateSchema, request: Request):
    sender = await authenticated_user_profile(request)
    sender_id = authenticated_account_id(request)
    receiver = await find_user_by_public_id(payload.receiver_id)
    receiver_id = str(receiver.get("account_id") or "") if receiver else ""
    if not receiver or receiver.get("account_status") == "deleted":
        raise HTTPException(status_code=404, detail="받는 회원을 찾을 수 없습니다.")
    if not receiver_id or receiver_id == sender_id:
        raise HTTPException(status_code=400, detail="자기 자신에게는 쪽지를 보낼 수 없습니다.")
    reply_to = None
    if payload.reply_to:
        reply_to = require_object_id(payload.reply_to, "reply_to")
        original = await direct_messages_collection.find_one({"_id": reply_to})
        if not original or original.get("sender_id") != receiver_id or original.get("receiver_id") != sender_id:
            raise HTTPException(status_code=400, detail="답장할 쪽지를 확인할 수 없습니다.")
    message = {
        "sender_id": sender_id,
        "sender_name": sender.get("nickname") or sender_id,
        "sender_profile_image_url": sender.get("profile_image_url"),
        "receiver_id": receiver_id,
        "receiver_name": receiver.get("nickname") or receiver_id,
        "content": payload.content.strip(),
        "is_read": False,
        "read_at": None,
        "reply_to": reply_to,
        "deleted_by_sender": False,
        "deleted_by_receiver": False,
        "created_at": datetime.utcnow(),
    }
    if not message["content"]:
        raise HTTPException(status_code=400, detail="쪽지 내용을 입력해 주세요.")
    result = await direct_messages_collection.insert_one(message)
    message["_id"] = result.inserted_id
    return serialize_direct_message(message, current_account_id=sender_id)


@app.get("/api/messages")
async def list_direct_messages(request: Request, box: str = "received", page: int = 1, size: int = 50):
    account_id = authenticated_account_id(request)
    if box not in {"received", "sent"}:
        raise HTTPException(status_code=400, detail="쪽지함 종류가 올바르지 않습니다.")
    page = max(1, page)
    size = max(1, min(size, 100))
    field = "receiver_id" if box == "received" else "sender_id"
    deleted_field = "deleted_by_receiver" if box == "received" else "deleted_by_sender"
    query = {field: account_id, deleted_field: {"$ne": True}}
    total = await direct_messages_collection.count_documents(query)
    messages = await direct_messages_collection.find(query).sort("created_at", -1).skip((page - 1) * size).limit(size).to_list(length=size)
    return {
        "items": [serialize_direct_message(item, current_account_id=account_id) for item in messages],
        "total": total,
        "page": page,
        "size": size,
    }


@app.get("/api/messages/unread-count")
async def count_unread_direct_messages(request: Request):
    account_id = authenticated_account_id(request)
    count = await direct_messages_collection.count_documents({
        "receiver_id": account_id,
        "is_read": False,
        "deleted_by_receiver": {"$ne": True},
    })
    return {"unread_count": count, "count": count}


@app.get("/api/messages/{message_id}")
async def get_direct_message(message_id: str, request: Request):
    message_object_id = require_object_id(message_id, "message_id")
    account_id = authenticated_account_id(request)
    message = await direct_messages_collection.find_one({"_id": message_object_id})
    if not message or account_id not in {message.get("sender_id"), message.get("receiver_id")}:
        raise HTTPException(status_code=404, detail="쪽지를 찾을 수 없습니다.")
    deleted_key = "deleted_by_sender" if message.get("sender_id") == account_id else "deleted_by_receiver"
    if message.get(deleted_key):
        raise HTTPException(status_code=404, detail="쪽지를 찾을 수 없습니다.")
    if message.get("receiver_id") == account_id and not message.get("is_read"):
        now = datetime.utcnow()
        await direct_messages_collection.update_one(
            {"_id": message_object_id},
            {"$set": {"is_read": True, "read_at": now}},
        )
        message["is_read"] = True
        message["read_at"] = now
    return serialize_direct_message(message, current_account_id=account_id)


@app.delete("/api/messages/{message_id}")
async def delete_direct_message(message_id: str, request: Request):
    message_object_id = require_object_id(message_id, "message_id")
    account_id = authenticated_account_id(request)
    message = await direct_messages_collection.find_one({"_id": message_object_id})
    if not message or account_id not in {message.get("sender_id"), message.get("receiver_id")}:
        raise HTTPException(status_code=404, detail="쪽지를 찾을 수 없습니다.")
    field = "deleted_by_sender" if message.get("sender_id") == account_id else "deleted_by_receiver"
    await direct_messages_collection.update_one({"_id": message_object_id}, {"$set": {field: True}})
    if message.get("deleted_by_sender" if field == "deleted_by_receiver" else "deleted_by_receiver"):
        await direct_messages_collection.delete_one({"_id": message_object_id})
    return {"success": True}


@app.get("/api/community/posts", response_description="而ㅻ??덊떚 寃뚯떆湲 紐⑸줉")
async def list_community_posts(request: Request, sort: str = "latest"):
    posts = await community_posts_collection.find(
        {"is_hidden": {"$ne": True}}
    ).to_list(length=200)
    if sort == "popular":
        posts.sort(
            key=lambda item: (
                item.get("like_count", item.get("likes", 0)),
                item.get("view_count", 0),
            ),
            reverse=True,
        )
    else:
        posts.sort(
            key=lambda item: serialize_datetime(item.get("created_at")),
            reverse=True,
        )

    account_id = str((getattr(request.state, "auth", None) or {}).get("account_id") or "") if request else ""
    post_ids = [post["_id"] for post in posts]
    scraps = await post_scraps_collection.find({
        "user_id": account_id,
        "post_id": {"$in": post_ids},
    }).to_list(length=len(post_ids)) if account_id and post_ids else []
    saved_ids = {str(item.get("post_id")) for item in scraps}
    return {"posts": [serialize_post(post, is_scrapped=str(post.get("_id")) in saved_ids) for post in posts]}


@app.post("/api/community/posts", response_description="?숉솕 寃뚯떆湲 怨듭쑀")
async def create_community_post(post: CommunityPostSchema, request: Request):
    post_dict = post.model_dump()
    author = await authenticated_user_profile(request)
    post_dict["author_account_id"] = authenticated_account_id(request)
    post_dict["author_name"] = author.get("nickname") or post_dict["author_account_id"]
    post_dict["author_profile_image_url"] = author.get("profile_image_url")
    if post.story_id:
        if not ObjectId.is_valid(post.story_id):
            raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?숉솕 ID?낅땲??")
        await require_story_owner(post.story_id, request)
        post_dict["story_id"] = post.story_id

    post_dict["comments"] = []
    post_dict["view_count"] = 0
    post_dict["like_count"] = 0
    post_dict["likes"] = 0
    post_dict["liked_by"] = []
    post_dict["source_collection"] = "community_posts"
    post_dict["moderation_status"] = "visible"
    post_dict["is_hidden"] = False
    post_dict["report_count"] = 0
    post_dict["last_activity_at"] = post.created_at or datetime.utcnow()
    post_dict["schema_version"] = 1

    result = await community_posts_collection.insert_one(post_dict)
    created = await community_posts_collection.find_one({"_id": result.inserted_id})
    if created:
        return serialize_post(created)

    raise HTTPException(status_code=500, detail="寃뚯떆湲 ????ㅽ뙣")


@app.get("/api/community/posts/{post_id}", response_description="寃뚯떆湲 ?곸꽭 議고쉶")
async def get_community_post(post_id: str, request: Request):
    if not ObjectId.is_valid(post_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? 寃뚯떆湲 ID?낅땲??")

    await community_posts_collection.update_one(
        {"_id": ObjectId(post_id), "is_hidden": {"$ne": True}},
        {"$inc": {"view_count": 1}},
    )
    post = await community_posts_collection.find_one(
        {"_id": ObjectId(post_id), "is_hidden": {"$ne": True}}
    )
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    account_id = str((getattr(request.state, "auth", None) or {}).get("account_id") or "")
    is_scrapped = bool(account_id and await post_scraps_collection.find_one({"user_id": account_id, "post_id": ObjectId(post_id)}))
    return serialize_post(post, is_scrapped=is_scrapped)


@app.post("/api/community/posts/{post_id}/like", response_description="Like community post")
async def like_community_post(post_id: str, like: LikeSchema, request: Request):
    if not ObjectId.is_valid(post_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? 寃뚯떆湲 ID?낅땲??")

    post_object_id = ObjectId(post_id)
    account_id = authenticated_account_id(request)
    post = await community_posts_collection.find_one({"_id": post_object_id})
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    liked_by = post.get("liked_by", [])
    if account_id in liked_by:
        await community_posts_collection.update_one(
            {"_id": post_object_id},
            {
                "$inc": {"like_count": -1, "likes": -1},
                "$pull": {"liked_by": account_id},
            },
        )
    else:
        await community_posts_collection.update_one(
            {"_id": post_object_id},
            {
                "$inc": {"like_count": 1, "likes": 1},
                "$addToSet": {"liked_by": account_id},
            },
        )

    post = await community_posts_collection.find_one({"_id": post_object_id})
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    return serialize_post(post)


@app.post("/api/community/posts/{post_id}/comments", response_description="寃뚯떆湲 ?볤? ?묒꽦")
async def add_community_comment(
    post_id: str,
    comment: CommunityCommentSchema,
    request: Request,
):
    if not ObjectId.is_valid(post_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? 寃뚯떆湲 ID?낅땲??")

    comment_dict = comment.model_dump()
    author = await authenticated_user_profile(request)
    comment_dict["author_account_id"] = authenticated_account_id(request)
    comment_dict["author_name"] = author.get("nickname") or comment_dict["author_account_id"]
    comment_dict["author_profile_image_url"] = author.get("profile_image_url")
    comment_dict["_id"] = ObjectId()
    comment_dict["schema_version"] = 2
    comment_dict["moderation_status"] = "visible"
    comment_dict["is_hidden"] = False
    comment_dict["report_count"] = 0

    result = await community_posts_collection.update_one(
        {"_id": ObjectId(post_id)},
        {
            "$push": {"comments": comment_dict},
            "$set": {"last_activity_at": comment.created_at or datetime.utcnow()},
        },
    )
    if result.modified_count == 0:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")

    post = await community_posts_collection.find_one({"_id": ObjectId(post_id)})
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    return serialize_post(post)


@app.delete("/api/community/posts/{post_id}", response_description="寃뚯떆湲 ??젣")
async def delete_community_post(
    post_id: str,
    owner: OwnerActionSchema,
    request: Request,
):
    if not ObjectId.is_valid(post_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? 寃뚯떆湲 ID?낅땲??")
    account_id = authenticated_account_id(request)

    post_object_id = ObjectId(post_id)
    post = await community_posts_collection.find_one({"_id": post_object_id})
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    if post.get("author_account_id") != account_id:
        raise HTTPException(status_code=403, detail="??寃뚯떆湲留???젣?????덉뒿?덈떎.")

    deleted_story_id = None
    if owner.delete_story:
        raw_story_id = post.get("story_id")
        if not raw_story_id:
            raise HTTPException(status_code=409, detail="저장된 동화와 연결된 게시글이 아닙니다.")
        deleted_story_id = str(raw_story_id)
        if not ObjectId.is_valid(deleted_story_id):
            raise HTTPException(status_code=409, detail="연결된 동화 ID가 올바르지 않습니다.")
        story_object_id = ObjectId(deleted_story_id)
        story = await stories_collection.find_one({"_id": story_object_id})
        if not story:
            raise HTTPException(status_code=404, detail="연결된 저장 동화를 찾을 수 없습니다.")
        await require_story_owner(deleted_story_id, request)
        await stories_collection.delete_one({"_id": story_object_id})
        await vocabularies_collection.delete_many(
            {"origin_story_id": {"$in": [deleted_story_id, story_object_id]}},
        )
        await community_posts_collection.update_many(
            {"story_id": {"$in": [deleted_story_id, story_object_id]}},
            {"$unset": {"story_id": ""}},
        )

    await community_posts_collection.delete_one({"_id": post_object_id})
    await post_scraps_collection.delete_many({"post_id": post_object_id})
    return {
        "message": "게시글을 삭제했습니다.",
        "post_id": post_id,
        "deleted_story_id": deleted_story_id,
    }


@app.delete(
    "/api/community/posts/{post_id}/comments/{comment_id}",
    response_description="寃뚯떆湲 ?볤? ??젣",
)
async def delete_community_comment(
    post_id: str,
    comment_id: str,
    owner: OwnerActionSchema,
    request: Request,
):
    if not ObjectId.is_valid(post_id) or not ObjectId.is_valid(comment_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ID?낅땲??")
    account_id = authenticated_account_id(request)

    post_object_id = ObjectId(post_id)
    comment_object_id = ObjectId(comment_id)
    post = await community_posts_collection.find_one({"_id": post_object_id})
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")

    comments = post.get("comments", [])
    target_comment = next(
        (comment for comment in comments if comment.get("_id") == comment_object_id),
        None,
    )
    if not target_comment:
        raise HTTPException(status_code=404, detail="?볤???李얠쓣 ???놁뒿?덈떎.")

    is_comment_owner = target_comment.get("author_account_id") == account_id
    is_post_owner = post.get("author_account_id") == account_id
    if not is_comment_owner and not is_post_owner:
        raise HTTPException(status_code=403, detail="???볤?留???젣?????덉뒿?덈떎.")

    await community_posts_collection.update_one(
        {"_id": post_object_id},
        {"$pull": {"comments": {"_id": comment_object_id}}},
    )
    updated = await community_posts_collection.find_one({"_id": post_object_id})
    if not updated:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    return serialize_post(updated)


async def resolve_report_target(payload: CommunityReportSchema) -> Dict[str, Any]:
    if not ObjectId.is_valid(payload.target_id):
        raise HTTPException(status_code=400, detail="신고 대상 ID가 올바르지 않습니다.")
    target_id = ObjectId(payload.target_id)
    if payload.target_type == "post":
        post = await community_posts_collection.find_one({"_id": target_id}, {"_id": 1})
        if not post:
            raise HTTPException(status_code=404, detail="신고할 게시물을 찾을 수 없습니다.")
        return {"target_id": target_id, "post_id": target_id}
    if payload.target_type == "comment":
        if not payload.post_id or not ObjectId.is_valid(payload.post_id):
            raise HTTPException(status_code=400, detail="댓글 신고에는 게시물 ID가 필요합니다.")
        post_id = ObjectId(payload.post_id)
        post = await community_posts_collection.find_one(
            {"_id": post_id, "comments._id": target_id},
            {"_id": 1},
        )
        if not post:
            raise HTTPException(status_code=404, detail="신고할 댓글을 찾을 수 없습니다.")
        return {"target_id": target_id, "post_id": post_id}

    user = await users_collection.find_one({"_id": target_id}, {"_id": 1})
    if not user:
        raise HTTPException(status_code=404, detail="신고할 사용자를 찾을 수 없습니다.")
    return {"target_id": target_id, "post_id": None}


@app.post("/api/community/reports", response_description="Create community report")
async def create_community_report(payload: CommunityReportSchema, request: Request):
    target = await resolve_report_target(payload)
    auth = getattr(request.state, "auth", None) or {}
    authenticated_account_id = str(auth.get("account_id") or "").strip()
    reporter_account_id = (
        payload.reporter_account_id.strip()
        if payload.reporter_account_id
        else authenticated_account_id
    )
    if reporter_account_id != authenticated_account_id:
        raise HTTPException(
            status_code=403,
            detail="You can only submit reports under your own account.",
        )
    if reporter_account_id:
        reporter = await users_collection.find_one(
            {"account_id": reporter_account_id, "account_status": {"$ne": "deleted"}},
            {"_id": 1},
        )
        if not reporter:
            raise HTTPException(status_code=404, detail="신고자 계정을 찾을 수 없습니다.")
        duplicate = await reports_collection.find_one(
            {
                "reporter_account_id": reporter_account_id,
                "target_type": payload.target_type,
                "target_id": target["target_id"],
                "status": "pending",
            }
        )
        if duplicate:
            return {
                "message": "이미 접수된 신고입니다.",
                "report": serialize_report(duplicate),
                "created": False,
            }

    now = datetime.utcnow()
    report_document = {
        "reporter_account_id": reporter_account_id,
        "target_type": payload.target_type,
        "target_id": target["target_id"],
        "post_id": target["post_id"],
        "reason": payload.reason.strip(),
        "details": payload.details.strip() if payload.details else None,
        "status": "pending",
        "action_taken": None,
        "resolution_note": None,
        "created_at": now,
        "resolved_at": None,
        "resolved_by": None,
        "schema_version": 1,
    }
    result = await reports_collection.insert_one(report_document)
    report_document["_id"] = result.inserted_id

    if payload.target_type == "post":
        await community_posts_collection.update_one(
            {"_id": target["target_id"]},
            {"$inc": {"report_count": 1}},
        )
    elif payload.target_type == "comment":
        await community_posts_collection.update_one(
            {
                "_id": target["post_id"],
                "comments._id": target["target_id"],
            },
            {"$inc": {"comments.$.report_count": 1}},
        )
    else:
        await users_collection.update_one(
            {"_id": target["target_id"]},
            {"$inc": {"report_count": 1}},
        )

    return {
        "message": "신고가 접수되었습니다.",
        "report": serialize_report(report_document),
        "created": True,
    }


@app.post(
    "/api/admin/users/{user_id}/warnings",
    response_description="Create user warning",
)
async def create_user_warning(
    user_id: str,
    warning: WarningCreateSchema,
    account_id: str,
):
    await require_admin(account_id)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="사용자 ID가 올바르지 않습니다.")
    user_object_id = ObjectId(user_id)
    user = await users_collection.find_one({"_id": user_object_id})
    if not user:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다.")
    if user.get("account_status") == "deleted":
        raise HTTPException(status_code=409, detail="탈퇴한 사용자에게 경고할 수 없습니다.")

    now = datetime.utcnow()
    document = {
        "user_id": user_object_id,
        "reason": warning.reason.strip(),
        "severity": warning.severity,
        "status": "active",
        "created_by": account_id,
        "created_at": now,
        "expires_at": warning.expires_at,
        "resolved_at": None,
        "schema_version": 1,
    }
    result = await user_warnings_collection.insert_one(document)
    document["_id"] = result.inserted_id
    await users_collection.update_one(
        {"_id": user_object_id},
        {
            "$inc": {"warning_count": 1},
            "$set": {
                "last_warning_at": now,
                "account_status": "warned",
            },
        },
    )
    return {
        "message": "경고가 기록되었습니다.",
        "warning": serialize_warning(document),
    }


@app.get("/api/admin/reports", response_description="List reports")
async def list_admin_reports(
    account_id: str,
    status: Optional[str] = None,
):
    await require_admin(account_id)
    query = {"status": status} if status else {}
    reports = await reports_collection.find(query).sort(
        "created_at",
        -1,
    ).to_list(length=500)
    return {"reports": [serialize_report(report) for report in reports]}


@app.get("/api/admin/warnings", response_description="List warnings")
async def list_admin_warnings(
    account_id: str,
    user_id: Optional[str] = None,
):
    await require_admin(account_id)
    query: Dict[str, Any] = {}
    if user_id:
        if not ObjectId.is_valid(user_id):
            raise HTTPException(status_code=400, detail="사용자 ID가 올바르지 않습니다.")
        query["user_id"] = ObjectId(user_id)
    warnings = await user_warnings_collection.find(query).sort(
        "created_at",
        -1,
    ).to_list(length=500)
    return {"warnings": [serialize_warning(warning) for warning in warnings]}


@app.patch(
    "/api/admin/warnings/{warning_id}",
    response_description="Resolve warning",
)
async def resolve_admin_warning(
    warning_id: str,
    resolution: WarningResolutionSchema,
    account_id: str,
):
    await require_admin(account_id)
    if not ObjectId.is_valid(warning_id):
        raise HTTPException(status_code=400, detail="경고 ID가 올바르지 않습니다.")
    now = datetime.utcnow()
    warning = await user_warnings_collection.find_one_and_update(
        {"_id": ObjectId(warning_id)},
        {
            "$set": {
                "status": resolution.status,
                "resolution_note": (
                    resolution.resolution_note.strip()
                    if resolution.resolution_note
                    else None
                ),
                "resolved_at": now,
                "resolved_by": account_id,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not warning:
        raise HTTPException(status_code=404, detail="경고를 찾을 수 없습니다.")

    active_count = await user_warnings_collection.count_documents(
        {"user_id": warning["user_id"], "status": "active"}
    )
    if active_count == 0:
        await users_collection.update_one(
            {
                "_id": warning["user_id"],
                "account_status": "warned",
            },
            {"$set": {"account_status": "active"}},
        )
    return {
        "message": "경고 처리가 저장되었습니다.",
        "warning": serialize_warning(warning),
    }


@app.patch("/api/admin/reports/{report_id}", response_description="Resolve report")
async def resolve_admin_report(
    report_id: str,
    resolution: ReportResolutionSchema,
    account_id: str,
):
    await require_admin(account_id)
    if not ObjectId.is_valid(report_id):
        raise HTTPException(status_code=400, detail="신고 ID가 올바르지 않습니다.")
    now = datetime.utcnow()
    report = await reports_collection.find_one_and_update(
        {"_id": ObjectId(report_id)},
        {
            "$set": {
                "status": resolution.status,
                "action_taken": resolution.action_taken,
                "resolution_note": (
                    resolution.resolution_note.strip()
                    if resolution.resolution_note
                    else None
                ),
                "resolved_at": now,
                "resolved_by": account_id,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not report:
        raise HTTPException(status_code=404, detail="신고를 찾을 수 없습니다.")

    if resolution.action_taken == "hide_content":
        if report.get("target_type") == "post":
            await community_posts_collection.update_one(
                {"_id": report["target_id"]},
                {
                    "$set": {
                        "is_hidden": True,
                        "moderation_status": "hidden",
                    }
                },
            )
        elif report.get("target_type") == "comment" and report.get("post_id"):
            await community_posts_collection.update_one(
                {
                    "_id": report["post_id"],
                    "comments._id": report["target_id"],
                },
                {
                    "$set": {
                        "comments.$.is_hidden": True,
                        "comments.$.moderation_status": "hidden",
                    }
                },
            )

    return {
        "message": "신고 처리가 저장되었습니다.",
        "report": serialize_report(report),
    }


def visible_notice_query(request: Request) -> dict:
    auth = getattr(request.state, "auth", None) or {}
    identifiers = [str(value) for value in (auth.get("account_id"), auth.get("uid")) if value]
    return {"is_published": True, "$or": [
        {"target": {"$exists": False}}, {"target": {"$in": [None, "", "all"]}},
        {"target": "users", "target_user_ids": {"$in": identifiers}},
    ]}


async def validate_notice_recipients(target: str, user_ids: List[str]) -> List[str]:
    if target == "all":
        return []
    ids = list(dict.fromkeys(value.strip() for value in user_ids if value.strip()))
    if not ids:
        raise HTTPException(status_code=422, detail="받는 회원을 한 명 이상 입력해 주세요.")
    users = await users_collection.find({"account_id": {"$in": ids}, "account_status": {"$ne": "deleted"}}, {"account_id": 1}).to_list(length=len(ids))
    if {u.get("account_id") for u in users} != set(ids):
        raise HTTPException(status_code=400, detail="존재하지 않거나 탈퇴한 회원 아이디가 있습니다.")
    return ids


@app.get("/api/notices", response_description="Published notices")
async def list_notices(request: Request, limit: int = 500):
    bounded_limit = max(1, min(int(limit), 500))
    notices = await notices_collection.find(
        visible_notice_query(request)
    ).sort(
        [("is_pinned", -1), ("published_at", -1), ("created_at", -1)]
    ).to_list(length=bounded_limit)
    return {"notices": [serialize_notice(notice) for notice in notices]}


@app.get("/api/notices/{notice_id}", response_description="Notice detail")
async def get_notice(notice_id: str, request: Request):
    if not ObjectId.is_valid(notice_id):
        raise HTTPException(status_code=400, detail="공지사항 ID가 올바르지 않습니다.")
    notice = await notices_collection.find_one(
        {"_id": ObjectId(notice_id), **visible_notice_query(request)}
    )
    if not notice:
        raise HTTPException(status_code=404, detail="공지사항을 찾을 수 없습니다.")
    return serialize_notice(notice)


@app.post("/api/admin/notices", response_description="Create notice")
async def create_admin_notice(payload: AdminNoticeCreateSchema):
    await require_admin(payload.account_id)
    recipients = await validate_notice_recipients(payload.target, payload.user_ids)
    now = datetime.utcnow()
    notice = {
        "title": payload.title.strip(),
        "content": payload.content.strip(),
        "is_pinned": payload.is_pinned,
        "is_published": True,
        "target": payload.target,
        "target_user_ids": recipients,
        "author_account_id": payload.account_id.strip(),
        "created_at": now,
        "published_at": now,
        "updated_at": now,
        "email_requested": payload.send_email,
        "email_delivery_status": "queued" if payload.send_email else "not_requested",
        "email_recipient_count": 0,
        "email_sent_count": 0,
        "email_failed_count": 0,
        "email_delivery_error": None,
        "schema_version": 1,
    }
    result = await notices_collection.insert_one(notice)
    notice["_id"] = result.inserted_id
    if payload.send_email:
        schedule_notice_email_delivery(result.inserted_id)
    return serialize_notice(notice, include_delivery_error=True)


@app.patch("/api/admin/notices/{notice_id}", response_description="Update notice")
async def update_admin_notice(
    notice_id: str,
    payload: AdminNoticeUpdateSchema,
):
    await require_admin(payload.account_id)
    if not ObjectId.is_valid(notice_id):
        raise HTTPException(status_code=400, detail="공지사항 ID가 올바르지 않습니다.")
    now = datetime.utcnow()
    target_changes = {}
    if payload.target is not None:
        target_changes = {"target": payload.target, "target_user_ids": await validate_notice_recipients(payload.target, payload.user_ids or [])}
    update_filter = {"_id": ObjectId(notice_id)}
    if target_changes:
        update_filter["email_delivery_status"] = {"$nin": ["queued", "sending"]}
    notice = await notices_collection.find_one_and_update(
        update_filter,
        {
            "$set": {
                "title": payload.title.strip(),
                "content": payload.content.strip(),
                "is_pinned": payload.is_pinned,
                **target_changes,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not notice:
        if target_changes and await notices_collection.find_one({"_id": ObjectId(notice_id)}):
            raise HTTPException(status_code=409, detail="메일 발송 중에는 공지 대상을 바꿀 수 없습니다.")
        raise HTTPException(status_code=404, detail="공지사항을 찾을 수 없습니다.")
    return serialize_notice(notice, include_delivery_error=True)


@app.post("/api/admin/notices/{notice_id}/email", response_description="Send notice email")
async def send_admin_notice_email(
    notice_id: str,
    payload: AdminNoticeEmailSchema,
):
    await require_admin(payload.account_id)
    if not ObjectId.is_valid(notice_id):
        raise HTTPException(status_code=400, detail="공지사항 ID가 올바르지 않습니다.")
    object_id = ObjectId(notice_id)
    notice = await notices_collection.find_one({"_id": object_id})
    if not notice:
        raise HTTPException(status_code=404, detail="공지사항을 찾을 수 없습니다.")
    if notice.get("email_delivery_status") in {"queued", "sending"}:
        return serialize_notice(notice, include_delivery_error=True)
    await notices_collection.update_one(
        {"_id": object_id},
        {
            "$set": {
                "email_requested": True,
                "email_delivery_status": "queued",
                "email_delivery_error": None,
                "updated_at": datetime.utcnow(),
            }
        },
    )
    notice["email_requested"] = True
    notice["email_delivery_status"] = "queued"
    notice["email_delivery_error"] = None
    schedule_notice_email_delivery(object_id)
    return serialize_notice(notice, include_delivery_error=True)


@app.delete("/api/admin/notices/{notice_id}", response_description="Delete notice")
async def delete_admin_notice(notice_id: str, account_id: str):
    await require_admin(account_id)
    if not ObjectId.is_valid(notice_id):
        raise HTTPException(status_code=400, detail="공지사항 ID가 올바르지 않습니다.")
    result = await notices_collection.delete_one({"_id": ObjectId(notice_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="공지사항을 찾을 수 없습니다.")
    return {"message": "공지사항이 삭제되었습니다.", "notice_id": notice_id}


@app.get("/api/admin/dashboard", response_description="Admin dashboard data")
async def get_admin_dashboard(account_id: str):
    await require_admin(account_id)

    users = await users_collection.find().to_list(length=500)
    stories = await stories_collection.find().to_list(length=500)
    vocabularies = await vocabularies_collection.find().to_list(length=1000)
    posts = await community_posts_collection.find().to_list(length=500)
    notices = await notices_collection.find().to_list(length=500)

    stories_by_user = {}
    for story in stories:
        stories_by_user[str(story.get("user_id", ""))] = (
            stories_by_user.get(str(story.get("user_id", "")), 0) + 1
        )

    vocab_by_user = {}
    for vocab in vocabularies:
        vocab_by_user[str(vocab.get("user_id", ""))] = (
            vocab_by_user.get(str(vocab.get("user_id", "")), 0) + 1
        )

    users.sort(
        key=lambda item: serialize_datetime(item.get("created_at")),
        reverse=True,
    )
    stories.sort(
        key=lambda item: serialize_datetime(item.get("updated_at") or item.get("created_at")),
        reverse=True,
    )
    vocabularies.sort(
        key=lambda item: serialize_datetime(item.get("saved_at") or item.get("created_at")),
        reverse=True,
    )
    posts.sort(
        key=lambda item: serialize_datetime(item.get("last_activity_at") or item.get("created_at")),
        reverse=True,
    )
    notices.sort(
        key=lambda item: (
            bool(item.get("is_pinned", False)),
            serialize_datetime(item.get("published_at") or item.get("created_at")),
        ),
        reverse=True,
    )

    comment_count = sum(len(post.get("comments", [])) for post in posts)
    hidden_post_count = sum(1 for post in posts if post.get("is_hidden", False))
    pending_report_count = await reports_collection.count_documents({"status": "pending"})
    active_warning_count = await user_warnings_collection.count_documents(
        {"status": "active"}
    )

    return {
        "stats": {
            "user_count": len(users),
            "local_user_count": sum(1 for user in users if user.get("provider", "local") == "local"),
            "social_user_count": sum(1 for user in users if user.get("provider", "local") != "local"),
            "story_count": len(stories),
            "shared_story_count": sum(1 for story in stories if story.get("is_shared", False)),
            "vocabulary_count": len(vocabularies),
            "community_post_count": len(posts),
            "comment_count": comment_count,
            "hidden_post_count": hidden_post_count,
            "pending_report_count": pending_report_count,
            "active_warning_count": active_warning_count,
            "notice_count": len(notices),
            "deleted_user_count": sum(
                1 for user in users if user.get("account_status") == "deleted"
            ),
        },
        "users": [
            serialize_admin_user(
                user,
                stories_by_user.get(str(user["_id"]), 0),
                vocab_by_user.get(str(user["_id"]), 0),
            )
            for user in users[:200]
        ],
        "stories": [serialize_admin_story(story) for story in stories[:200]],
        "community_posts": [serialize_admin_post(post) for post in posts[:200]],
        "notices": [
            serialize_notice(notice, include_delivery_error=True)
            for notice in notices[:200]
        ],
        "vocabularies": [serialize_vocabulary(vocab) for vocab in vocabularies[:300]],
    }


@app.patch("/api/admin/users/{user_id}/status")
async def update_admin_user_status(user_id: str, payload: AdminUserStatusSchema, request: Request):
    admin_id = authenticated_account_id(request)
    await require_admin(admin_id)
    if payload.status not in {"active", "banned"}:
        raise HTTPException(status_code=422, detail="지원하지 않는 계정 상태입니다.")
    reason = payload.reason.strip()
    if len(reason) > 500 or (payload.status == "banned" and not reason):
        raise HTTPException(status_code=422, detail="정지 사유를 1~500자로 입력해 주세요.")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="회원 ID가 올바르지 않습니다.")
    user = await users_collection.find_one({"_id": ObjectId(user_id)})
    if not user:
        raise HTTPException(status_code=404, detail="회원을 찾을 수 없습니다.")
    if is_admin_account_id(user.get("account_id")) or user.get("role") == "admin":
        raise HTTPException(status_code=403, detail="관리자 계정의 상태는 변경할 수 없습니다.")
    if "deleted" in {user.get("account_status"), user.get("status")}:
        raise HTTPException(status_code=409, detail="탈퇴한 계정의 상태는 변경할 수 없습니다.")
    changes = {
        "account_status": payload.status,
        "status": payload.status,
        "status_reason": reason if payload.status == "banned" else None,
        "status_changed_by": admin_id,
        "status_changed_at": datetime.utcnow(),
    }
    result = await users_collection.update_one(
        {"_id": user["_id"], "account_status": {"$ne": "deleted"}, "status": {"$ne": "deleted"}},
        {"$set": changes},
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=409, detail="계정 상태가 변경되어 다시 확인해야 합니다.")
    user.update(changes)
    return serialize_admin_user(user)


@app.delete("/api/admin/users/{user_id}", response_description="愿由ъ옄 ?뚯썝 ??젣")
async def admin_delete_user(user_id: str, account_id: str):
    await require_admin(account_id)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?ъ슜??ID?낅땲??")

    user_object_id = ObjectId(user_id)
    user = await users_collection.find_one({"_id": user_object_id})
    if not user:
        raise HTTPException(status_code=404, detail="?뚯썝??李얠쓣 ???놁뒿?덈떎.")
    if is_admin_account_id(user.get("account_id")):
        raise HTTPException(status_code=400, detail="愿由ъ옄 怨꾩젙? ??젣?????놁뒿?덈떎.")

    if user.get("account_status") == "deleted":
        return {
            "message": "이미 탈퇴 처리된 사용자입니다.",
            "user_id": user_id,
            "status": "deleted",
        }

    result = await soft_delete_user_account(
        user,
        reason="관리자 처리",
        deleted_by=account_id,
    )
    return {"message": "회원 개인정보 익명화와 탈퇴 처리가 완료되었습니다.", **result}


@app.get("/api/admin/stories/{story_id}")
async def get_admin_story(story_id: str, request: Request):
    await require_admin(authenticated_account_id(request))
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="동화 ID가 올바르지 않습니다.")
    story = await stories_collection.find_one({"_id": ObjectId(story_id)})
    if not story:
        raise HTTPException(status_code=404, detail="동화를 찾을 수 없습니다.")
    serialized = serialize_story(story)
    return {**serialize_admin_story(story), "scenes": serialized["scenes"]}


@app.delete("/api/admin/stories/{story_id}", response_description="愿由ъ옄 ?숉솕 ??젣")
async def admin_delete_story(story_id: str, account_id: str):
    await require_admin(account_id)
    if not ObjectId.is_valid(story_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?숉솕 ID?낅땲??")

    story_object_id = ObjectId(story_id)
    story = await stories_collection.find_one({"_id": story_object_id})
    if not story:
        raise HTTPException(status_code=404, detail="?숉솕瑜?李얠쓣 ???놁뒿?덈떎.")

    await stories_collection.delete_one({"_id": story_object_id})
    await vocabularies_collection.delete_many(
        {"origin_story_id": {"$in": [story_id, story_object_id]}},
    )
    await community_posts_collection.update_many(
        {"story_id": {"$in": [story_id, story_object_id]}},
        {"$unset": {"story_id": ""}},
    )
    return {"message": "?숉솕媛 ??젣?섏뿀?듬땲??", "story_id": story_id}


@app.delete("/api/admin/vocabularies/{vocab_id}", response_description="愿由ъ옄 ?⑥뼱 ??젣")
async def admin_delete_vocabulary(vocab_id: str, account_id: str):
    await require_admin(account_id)
    if not ObjectId.is_valid(vocab_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? ?⑥뼱 ID?낅땲??")

    result = await vocabularies_collection.delete_one({"_id": ObjectId(vocab_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="?⑥뼱瑜?李얠쓣 ???놁뒿?덈떎.")
    return {"message": "?⑥뼱媛 ??젣?섏뿀?듬땲??", "vocab_id": vocab_id}


@app.delete("/api/admin/community/posts/{post_id}", response_description="愿由ъ옄 寃뚯떆湲 ??젣")
async def admin_delete_community_post(post_id: str, account_id: str):
    await require_admin(account_id)
    if not ObjectId.is_valid(post_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? 寃뚯떆湲 ID?낅땲??")

    result = await community_posts_collection.delete_one({"_id": ObjectId(post_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    return {"message": "寃뚯떆湲????젣?섏뿀?듬땲??", "post_id": post_id}


@app.patch("/api/admin/community/posts/{post_id}/visibility", response_description="愿由ъ옄 寃뚯떆湲 ?④? 泥섎━")
async def admin_update_post_visibility(post_id: str, visibility: AdminVisibilitySchema):
    await require_admin(visibility.account_id)
    if not ObjectId.is_valid(post_id):
        raise HTTPException(status_code=400, detail="?좏슚?섏? ?딆? 寃뚯떆湲 ID?낅땲??")

    status = "hidden" if visibility.is_hidden else "visible"
    result = await community_posts_collection.update_one(
        {"_id": ObjectId(post_id)},
        {"$set": {"is_hidden": visibility.is_hidden, "moderation_status": status}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")

    post = await community_posts_collection.find_one({"_id": ObjectId(post_id)})
    if not post:
        raise HTTPException(status_code=404, detail="寃뚯떆湲??李얠쓣 ???놁뒿?덈떎.")
    return serialize_admin_post(post)


# Wrap the complete app so CORS headers are also added to responses returned
# early by authentication middleware (for example, expired-session 401s).
app = CORSMiddleware(
    app=app,
    allow_origins=configured_cors_origins(),
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)
