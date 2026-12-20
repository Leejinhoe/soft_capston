"""Verify provider-issued social tokens before creating a local session."""
import asyncio
import logging
import os
import re

import httpx
from fastapi import HTTPException

logger = logging.getLogger(__name__)


def _safe_verification_error(error: Exception, token: str) -> str:
    detail = str(error).replace(token, "[token redacted]") if token else str(error)
    time_skew = re.search(r"Token used too early,\s*(\d+)\s*<\s*(\d+)", detail)
    if time_skew:
        difference = abs(int(time_skew.group(1)) - int(time_skew.group(2)))
        detail = f"Token used too early (clock difference: {difference}s)"
    detail = re.sub(
        r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        "[email redacted]",
        detail,
    )
    detail = re.sub(r"\b\d{10,}\b", "[id redacted]", detail)
    return " ".join(detail.split())[:240]


async def verify_social_token(
    provider: str, token: str, token_type: str = "provider"
) -> dict:
    if not token or len(token) > 8192:
        raise HTTPException(status_code=400, detail="소셜 인증 토큰을 확인해 주세요.")
    if provider == "google":
        verification_stage = "initialize"
        try:
            from google.auth.transport.requests import Request
            from google.oauth2 import id_token
            request = Request()
            if token_type == "firebase":
                project_id = os.getenv("FIREBASE_PROJECT_ID", "").strip()
                if not project_id:
                    raise HTTPException(
                        status_code=503, detail="Firebase Google 로그인 설정이 필요합니다."
                    )
                verification_stage = "verify_firebase_id_token"
                info = await asyncio.to_thread(
                    id_token.verify_firebase_token,
                    token,
                    request,
                    audience=project_id,
                    clock_skew_in_seconds=60,
                )
                firebase_claims = info.get("firebase") or {}
                verification_stage = "check_firebase_google_provider"
                if firebase_claims.get("sign_in_provider") != "google.com":
                    raise ValueError("Token was not issued by Google sign-in")
                identities = firebase_claims.get("identities") or {}
                google_ids = identities.get("google.com") or []
                verification_stage = "read_google_identity"
                subject = str(google_ids[0] if google_ids else "").strip()
            elif token_type == "provider":
                client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
                if not client_id:
                    raise HTTPException(
                        status_code=503, detail="구글 로그인 설정이 필요합니다."
                    )
                verification_stage = "verify_google_id_token"
                info = await asyncio.to_thread(
                    id_token.verify_oauth2_token, token, request, client_id
                )
                verification_stage = "check_google_issuer"
                if info.get("iss") not in {
                    "accounts.google.com",
                    "https://accounts.google.com",
                }:
                    raise ValueError("Invalid issuer")
                subject = str(info.get("sub") or "").strip()
            else:
                raise HTTPException(status_code=400, detail="지원하지 않는 인증 토큰입니다.")

            verification_stage = "check_google_subject"
            if not subject:
                raise ValueError("Missing Google identity")
            return {
                "id": subject,
                "nickname": str(info.get("name") or "구글 사용자"),
                "email": info.get("email")
                if info.get("email_verified") is True
                else None,
            }
        except HTTPException:
            raise
        except Exception as error:
            logger.warning(
                "Google social token rejected (stage=%s, error_type=%s, detail=%s)",
                verification_stage,
                type(error).__name__,
                _safe_verification_error(error, token),
            )
            raise HTTPException(status_code=401, detail="구글 인증을 확인하지 못했습니다.") from error
    if token_type != "provider":
        raise HTTPException(status_code=400, detail="지원하지 않는 인증 토큰입니다.")
    if provider == "kakao":
        app_id = os.getenv("KAKAO_APP_ID", "").strip()
        if not app_id:
            raise HTTPException(status_code=503, detail="카카오 앱 ID 설정이 필요합니다.")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                headers = {"Authorization": f"Bearer {token}"}
                token_info = await client.get("https://kapi.kakao.com/v1/user/access_token_info", headers=headers)
                token_info.raise_for_status()
                token_data = token_info.json()
                if str(token_data.get("app_id")) != app_id:
                    raise ValueError("Token belongs to a different Kakao app")
                response = await client.get("https://kapi.kakao.com/v2/user/me", headers=headers)
                response.raise_for_status()
                data = response.json()
            subject = str(data.get("id") or "").strip()
            if not subject or subject != str(token_data.get("id") or ""):
                raise ValueError("Mismatched Kakao user")
            account = data.get("kakao_account") or {}
            profile = account.get("profile") or {}
            return {"id": subject, "nickname": str(profile.get("nickname") or "카카오 사용자"),
                    "email": account.get("email") if account.get("is_email_verified") is True else None}
        except Exception as error:
            raise HTTPException(status_code=401, detail="카카오 인증을 확인하지 못했습니다.") from error
    raise HTTPException(status_code=400, detail="지원하지 않는 로그인 방식입니다.")
