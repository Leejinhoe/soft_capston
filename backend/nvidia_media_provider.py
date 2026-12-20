"""NVIDIA Build API adapters for FLUX 3 Image Klein and Cosmos3-nano."""

from __future__ import annotations

import base64
import os
from typing import Any, Dict, Optional

import httpx

from hf_media_common import HfMediaError


NVIDIA_API_KEY = (
    os.getenv("NVIDIA_API_KEY")
    or os.getenv("NVIDIA_NIM_API_KEY")
    or ""
).strip()
NVIDIA_FLUX_API_URL = (
    os.getenv("NVIDIA_FLUX_API_URL")
    or "https://ai.api.nvidia.com/v1/genai/black-forest-labs/flux.1-schnell"
).strip()
NVIDIA_FLUX3_API_URL = (
    os.getenv("NVIDIA_FLUX3_API_URL")
    or "https://ai.api.nvidia.com/v1/genai/black-forest-labs/flux-3-image-klein"
).strip()
NVIDIA_COSMOS_API_URL = (
    os.getenv("NVIDIA_COSMOS_API_URL")
    or "https://ai.api.nvidia.com/v1/cosmos/nvidia/cosmos3-nano"
).strip()
STORY_IMAGE_PROVIDER = os.getenv(
    "STORY_IMAGE_PROVIDER", "nvidia-flux3" if NVIDIA_API_KEY else "local"
).strip().lower()
STORY_VIDEO_PROVIDER = os.getenv(
    "STORY_VIDEO_PROVIDER",
    "nvidia-cosmos3-nano" if NVIDIA_API_KEY else "local-animation",
).strip().lower()
COSMOS_RESOLUTION = os.getenv("NVIDIA_COSMOS_RESOLUTION", "720_1_1").strip()
COSMOS_FPS = min(max(int(os.getenv("NVIDIA_COSMOS_FPS", "24")), 1), 60)
COSMOS_STEPS = min(max(int(os.getenv("NVIDIA_COSMOS_STEPS", "35")), 1), 100)
COSMOS_TIMEOUT_SECONDS = min(
    max(float(os.getenv("NVIDIA_COSMOS_TIMEOUT_SECONDS", "900")), 30.0),
    1800.0,
)
FLUX_TIMEOUT_SECONDS = min(
    max(float(os.getenv("NVIDIA_FLUX_TIMEOUT_SECONDS", "240")), 15.0),
    900.0,
)

_FLUX_DIMENSIONS = (768, 832, 896, 960, 1024, 1088, 1152, 1216, 1280, 1344)
_COSMOS_MAX_FRAMES = {"256": 397, "480": 297, "720": 197}
_COSMOS_RESOLUTIONS = {
    f"{tier}_{aspect}"
    for tier in ("256", "480", "720")
    for aspect in ("16_9", "1_1", "9_16", "4_3", "3_4")
}
_COSMOS_RESOLUTIONS.update({"256", "480", "720"})


def flux_selected() -> bool:
    return STORY_IMAGE_PROVIDER in {
        "nvidia", "nvidia-flux", "flux.1-schnell", "nvidia-flux3",
        "flux-3-image-klein", "flux3",
    }


def flux3_selected() -> bool:
    return STORY_IMAGE_PROVIDER in {"nvidia-flux3", "flux-3-image-klein", "flux3"}


def cosmos_selected() -> bool:
    return STORY_VIDEO_PROVIDER in {"nvidia", "nvidia-cosmos3-nano", "cosmos3-nano"}


def nvidia_media_selected() -> bool:
    return flux_selected() or cosmos_selected()


def get_nvidia_media_config() -> Dict[str, Any]:
    image_selected = flux_selected()
    video_selected = cosmos_selected()
    configured = bool(NVIDIA_API_KEY)
    missing = []
    if (image_selected or video_selected) and not configured:
        missing.append("NVIDIA_API_KEY")
    return {
        "provider": "nvidia-build",
        "mode": "nvidia_build_api",
        "configured": configured if (image_selected or video_selected) else False,
        "api_key_configured": configured,
        "image_provider": "nvidia-build" if image_selected else STORY_IMAGE_PROVIDER,
        "image_model": (
            "black-forest-labs/FLUX-3-Image-Klein"
            if flux3_selected()
            else "black-forest-labs/FLUX.1-schnell"
            if image_selected
            else None
        ),
        "image_selected": image_selected,
        "video_provider": "nvidia-build" if video_selected else STORY_VIDEO_PROVIDER,
        "video_model": "nvidia/cosmos3-nano" if video_selected else None,
        "video_selected": video_selected,
        "video_supported": video_selected,
        "video_resolution": COSMOS_RESOLUTION if video_selected else None,
        "video_fps": COSMOS_FPS if video_selected else None,
        "configuration_error": (
            f"DB 서버 .env에 {', '.join(missing)}를 설정해 주세요."
            if missing
            else None
        ),
        "connection_check": "verified_on_generation",
    }


def _require_api_key() -> str:
    if not NVIDIA_API_KEY:
        raise HfMediaError(
            "NVIDIA_API_KEY is missing. Add the NVIDIA Build API key to the DB server .env."
        )
    return NVIDIA_API_KEY


def _nearest_flux_dimension(value: int) -> int:
    return min(_FLUX_DIMENSIONS, key=lambda candidate: abs(candidate - int(value)))


def _error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return " ".join(response.text.split())[:500]
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            detail = error.get("message") or error.get("detail")
        else:
            detail = error or payload.get("detail") or payload.get("message")
        if detail:
            return " ".join(str(detail).split())[:500]
    return "NVIDIA API returned an error response."


async def generate_flux_background(
    *,
    story_text: str,
    genre: Optional[str],
    width: int,
    height: int,
    visual_context: Optional[Dict[str, Any]] = None,
    seed: Optional[int] = None,
    steps: int = 4,
) -> Dict[str, Any]:
    """Generate a character-free story background; existing cast art is composited afterward."""
    api_key = _require_api_key()
    scene = " ".join(str(story_text or "").split())[:900]
    context = visual_context or {}
    props = ", ".join(str(item) for item in context.get("prop_tags", [])[:8])
    effects = ", ".join(str(item) for item in context.get("effect_tags", [])[:6])
    prompt = (
        "A polished Korean children's picture-book illustration background, "
        "storybook painting, warm cinematic lighting, rich but gentle colors, "
        "clear readable environment, suitable for a child-friendly fairytale. "
        "Environment only: no people, no animals, no characters, no text, "
        "no lettering, no logo, no watermark. "
        f"Genre and setting: {genre or 'fairytale'}. Scene context: {scene}."
    )
    if props:
        prompt += f" Important scene objects: {props}."
    if effects:
        prompt += f" Atmosphere: {effects}."

    payload: Dict[str, Any] = {
        "prompt": prompt[:10000],
        "width": _nearest_flux_dimension(width),
        "height": _nearest_flux_dimension(height),
        "steps": min(max(int(steps), 1), 4),
    }
    if seed is not None:
        payload["seed"] = int(seed)
    timeout = httpx.Timeout(FLUX_TIMEOUT_SECONDS, connect=20.0, write=60.0, pool=20.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(
                NVIDIA_FLUX_API_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise HfMediaError(
            "NVIDIA FLUX 삽화 생성 요청이 시간 초과되었습니다. 잠시 후 다시 시도해 주세요."
        ) from exc
    except httpx.TransportError as exc:
        raise HfMediaError(
            "NVIDIA FLUX 삽화 생성 서버에 연결하지 못했습니다. 네트워크와 서버 상태를 확인해 주세요."
        ) from exc

    if response.status_code >= 400:
        raise HfMediaError(
            f"NVIDIA FLUX image generation failed (HTTP {response.status_code}): "
            f"{_error_detail(response)}"
        )
    try:
        artifacts = response.json().get("artifacts") or []
        artifact = artifacts[0]
        finish_reason = artifact.get("finishReason")
        if finish_reason == "CONTENT_FILTERED":
            raise HfMediaError("NVIDIA FLUX did not return an image (CONTENT_FILTERED).")
        if finish_reason not in (None, "SUCCESS"):
            raise HfMediaError(
                f"NVIDIA FLUX did not return an image ({finish_reason})."
            )
        image_bytes = base64.b64decode(artifact["base64"], validate=True)
    except HfMediaError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise HfMediaError("NVIDIA FLUX returned an invalid image response.") from exc
    if not image_bytes or len(image_bytes) > 20_000_000:
        raise HfMediaError("NVIDIA FLUX returned an empty or oversized image.")
    return {
        "image_bytes": image_bytes,
        "content_type": "image/jpeg",
        "provider": "nvidia-build",
        "model": "black-forest-labs/FLUX.1-schnell",
        "prompt": prompt,
        "parameters": payload,
    }


def _flux3_dimension(value: int) -> int:
    return min(1568, max(512, int(round(int(value) / 16) * 16)))


def _prompt_piece(value: Any, limit: int) -> str:
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(item) for item in value[:8])
    return " ".join(str(value or "").split())[:limit]


async def generate_flux3_scene(
    *,
    story_text: str,
    genre: Optional[str],
    width: int,
    height: int,
    character_name: Optional[str] = None,
    character_description: Optional[str] = None,
    character_style_prompt: Optional[str] = None,
    character_asset: Optional[Dict[str, Any]] = None,
    secondary_character_name: Optional[str] = None,
    secondary_character_description: Optional[str] = None,
    secondary_character_style_prompt: Optional[str] = None,
    secondary_character_asset: Optional[Dict[str, Any]] = None,
    visual_context: Optional[Dict[str, Any]] = None,
    steps: int = 16,
) -> Dict[str, Any]:
    """Generate the whole illustration at once rather than compositing cutouts."""
    api_key = _require_api_key()
    context = visual_context or {}
    scene = _prompt_piece(story_text, 950)
    protagonist = _prompt_piece(character_name, 80) or "the story's child protagonist"
    appearance = _prompt_piece(character_description, 320)
    style = _prompt_piece(character_style_prompt, 220)
    pose = _prompt_piece((character_asset or {}).get("pose"), 80)
    emotion = _prompt_piece((character_asset or {}).get("emotion"), 80)
    partner_name = _prompt_piece(secondary_character_name, 80)
    partner_appearance = _prompt_piece(secondary_character_description, 260)
    partner_style = _prompt_piece(secondary_character_style_prompt, 160)
    partner_pose = _prompt_piece((secondary_character_asset or {}).get("pose"), 80)
    partner_emotion = _prompt_piece((secondary_character_asset or {}).get("emotion"), 80)
    props = _prompt_piece(context.get("prop_tags", []), 140)
    effects = _prompt_piece(context.get("effect_tags", []), 120)

    prompt_parts = [
        "A single, cohesive full-frame illustration for a Korean children's fairy-tale picture book. ",
        "Hand-painted watercolor and soft gouache on lightly textured paper, delicate pencil and warm sepia ink outlines, ",
        "gentle expressive faces, rounded child-friendly shapes, rich natural storybook detail, warm cream and ochre light, ",
        "forest sage green and muted sky blue palette. Paint characters and environment together in one consistent scene, ",
        "with matching perspective, light, shadows, and watercolor texture. ",
        f"Setting and action: {scene}. Genre: {_prompt_piece(genre, 60) or 'fairy tale'}. ",
        f"Main character, {protagonist}: {appearance or 'a child hero from a gentle fairy tale'}. ",
    ]
    if style:
        prompt_parts.append(f"Keep this character design: {style}. ")
    if pose or emotion:
        prompt_parts.append(
            f"The character is {pose or 'in the scene'} with a {emotion or 'natural'} expression. "
        )
    if partner_name:
        prompt_parts.append(
            f"Also show {partner_name} naturally sharing the same scene: "
            f"{partner_appearance or 'a friendly story character'}. "
        )
        if partner_style:
            prompt_parts.append(f"Keep their design: {partner_style}. ")
        if partner_pose or partner_emotion:
            prompt_parts.append(
                f"Their pose is {partner_pose or 'natural'} and expression is "
                f"{partner_emotion or 'gentle'}. "
            )
    if props:
        prompt_parts.append(f"Include story objects: {props}. ")
    if effects:
        prompt_parts.append(f"Atmosphere: {effects}. ")
    prompt = "".join(prompt_parts)[:2000]
    payload = {
        "prompt": prompt,
        "width": _flux3_dimension(width),
        "height": _flux3_dimension(height),
        "steps": min(max(int(steps), 1), 50),
        "cfg_scale": 3.5,
        "samples": 1,
    }
    if payload["width"] * payload["height"] > 1_062_400:
        payload["width"] = payload["height"] = 1024

    timeout = httpx.Timeout(FLUX_TIMEOUT_SECONDS, connect=20.0, write=60.0, pool=20.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(
                NVIDIA_FLUX3_API_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise HfMediaError(
            "NVIDIA FLUX 3 삽화 생성 요청이 시간 초과되었습니다. 잠시 후 다시 시도해 주세요."
        ) from exc
    except httpx.TransportError as exc:
        raise HfMediaError(
            "NVIDIA FLUX 3 삽화 생성 서버에 연결하지 못했습니다. 네트워크와 서버 상태를 확인해 주세요."
        ) from exc

    if response.status_code >= 400:
        raise HfMediaError(
            f"NVIDIA FLUX 3 image generation failed (HTTP {response.status_code}): "
            f"{_error_detail(response)}"
        )
    try:
        artifacts = response.json().get("artifacts") or []
        artifact = artifacts[0]
        finish_reason = artifact.get("finishReason")
        if finish_reason == "CONTENT_FILTERED":
            raise HfMediaError("NVIDIA FLUX 3 did not return an image (CONTENT_FILTERED).")
        if finish_reason not in (None, "SUCCESS"):
            raise HfMediaError(f"NVIDIA FLUX 3 did not return an image ({finish_reason}).")
        image_bytes = base64.b64decode(artifact["base64"], validate=True)
    except HfMediaError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise HfMediaError("NVIDIA FLUX 3 returned an invalid image response.") from exc
    if not image_bytes or len(image_bytes) > 20_000_000:
        raise HfMediaError("NVIDIA FLUX 3 returned an empty or oversized image.")
    return {
        "image_bytes": image_bytes,
        "content_type": "image/jpeg",
        "provider": "nvidia-build",
        "model": "black-forest-labs/flux-3-image-klein",
        "prompt": prompt,
        "parameters": payload,
    }


def _image_mime(image_bytes: bytes) -> str:
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    raise HfMediaError("Cosmos image-to-video input must be PNG, JPEG, or WebP.")


def _cosmos_frame_limit(resolution: str) -> int:
    tier = resolution.split("_", 1)[0]
    return _COSMOS_MAX_FRAMES.get(tier, _COSMOS_MAX_FRAMES["720"])


async def generate_cosmos_video(
    *,
    image_bytes: bytes,
    prompt: str,
    num_frames: int,
    source_fps: int,
    seed: Optional[int] = None,
) -> Dict[str, Any]:
    """Animate the supplied story illustration with the hosted Cosmos3-nano API."""
    api_key = _require_api_key()
    if not image_bytes:
        raise HfMediaError("Cosmos image-to-video input image is empty.")
    if COSMOS_RESOLUTION not in _COSMOS_RESOLUTIONS:
        raise HfMediaError(
            "NVIDIA_COSMOS_RESOLUTION must be a supported tier/aspect value, "
            "such as 480_1_1 or 720_1_1."
        )
    mime = _image_mime(image_bytes)
    source_rate = max(int(source_fps or COSMOS_FPS), 1)
    duration = max(int(num_frames), 1) / source_rate
    max_frames = _cosmos_frame_limit(COSMOS_RESOLUTION)
    output_frames = min(max(int(round(duration * COSMOS_FPS)), 25), max_frames)
    safe_prompt = (
        f"{prompt} Preserve the illustration's characters, clothing, colors, and composition. "
        "Use gentle, natural motion only. Keep the characters' eyes open; do not blink. "
        "Do not add or remove characters, props, or text."
    )[:20000]
    payload: Dict[str, Any] = {
        "model_mode": "image2video",
        "prompt": safe_prompt,
        "input_reference": f"data:{mime};base64,{base64.b64encode(image_bytes).decode('ascii')}",
        "resolution": COSMOS_RESOLUTION,
        "num_frames": output_frames,
        "fps": COSMOS_FPS,
        "num_inference_steps": COSMOS_STEPS,
    }
    if seed is not None:
        payload["seed"] = int(seed)
    timeout = httpx.Timeout(
        COSMOS_TIMEOUT_SECONDS,
        connect=30.0,
        write=120.0,
        pool=30.0,
    )
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(
                NVIDIA_COSMOS_API_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise HfMediaError("NVIDIA Cosmos video request timed out.") from exc
    except httpx.TransportError as exc:
        raise HfMediaError("Could not connect to NVIDIA Cosmos video API.") from exc

    if response.status_code == 404:
        raise HfMediaError(
            "NVIDIA Cosmos 영상 API 주소가 404를 반환했습니다. "
            "NVIDIA Build의 모델 제공 상태와 API 주소를 확인해 주세요."
        )
    if response.status_code >= 400:
        raise HfMediaError(
            f"NVIDIA Cosmos video generation failed (HTTP {response.status_code}): "
            f"{_error_detail(response)}"
        )
    try:
        video_bytes = base64.b64decode(response.json()["b64_video"], validate=True)
    except Exception as exc:
        raise HfMediaError("NVIDIA Cosmos returned an invalid video response.") from exc
    if len(video_bytes) < 12 or len(video_bytes) > 100_000_000 or video_bytes[4:8] != b"ftyp":
        raise HfMediaError("NVIDIA Cosmos did not return a valid MP4 video.")
    return {
        "video_bytes": video_bytes,
        "content_type": "video/mp4",
        "provider": "nvidia-build",
        "model": "nvidia/cosmos3-nano",
        "prompt": safe_prompt,
        "parameters": {
            "model_mode": "image2video",
            "resolution": COSMOS_RESOLUTION,
            "num_frames": output_frames,
            "frame_rate": COSMOS_FPS,
            "duration_seconds": round(output_frames / COSMOS_FPS, 3),
            "num_inference_steps": COSMOS_STEPS,
        },
    }
