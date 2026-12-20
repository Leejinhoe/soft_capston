"""Authenticated DB routes proxy story generation to the integrated Colab server."""
import asyncio
import os
import time
from urllib.parse import urlsplit

import httpx

class ColabStoryError(RuntimeError):
    pass

def _base():
    base = (os.getenv("AI_API_BASE_URL") or os.getenv("STORY_API_BASE_URL") or "").strip().rstrip("/")
    url = urlsplit(base)
    if not url.netloc or not (url.scheme == "https" or
                              (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1"})):
        raise ColabStoryError("DB 서버에 안전한 AI_API_BASE_URL을 설정해 주세요.")
    return base

def llm_readiness():
    try:
        _base()
        return {"provider": "colab-qwen-lora", "configured": True, "connection_check": "verified_on_request"}
    except ColabStoryError as exc:
        return {"provider": "colab-qwen-lora", "configured": False, "configuration_error": str(exc)}

async def _request(client, method, path, payload=None):
    try:
        response = await client.request(method, _base() + path, json=payload)
        if response.status_code >= 400:
            raise ColabStoryError(f"Colab 서버 요청 실패 (HTTP {response.status_code}).")
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ColabStoryError("Colab 서버에 연결하지 못했습니다.") from exc
    if not isinstance(data, dict):
        raise ColabStoryError("Colab 서버 응답 형식이 올바르지 않습니다.")
    return data

async def _post(path, payload):
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=15), follow_redirects=False) as client:
        return await _request(client, "POST", path, payload)

async def generate_story_start(payload):
    payload = dict(payload)
    context = {k: payload[k] for k in ("age", "character_context", "story_cast", "character_overrides")
               if payload.get(k)}
    if context:
        import json
        payload["prompt"] = str(payload.get("prompt") or "") + "\n인물 및 독자 설정: " + json.dumps(context, ensure_ascii=False)
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=15), follow_redirects=False) as client:
        result = await _request(client, "POST", "/story/start", payload)
        job_id = result.get("job_id")
        if not isinstance(job_id, str) or not job_id or not all(c.isalnum() or c in "_-" for c in job_id):
            raise ColabStoryError("Colab 생성 작업 ID가 올바르지 않습니다.")
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            job = await _request(client, "GET", "/story/start/jobs/" + job_id)
            if job.get("status") == "completed" and isinstance(job.get("result"), dict):
                return job["result"]
            if job.get("status") == "failed":
                raise ColabStoryError("Colab 동화 생성에 실패했습니다.")
            await asyncio.sleep(2)
        raise ColabStoryError("Colab 동화 생성 시간이 초과됐습니다.")

async def generate_story_continue(payload):
    return await _post("/story/continue", payload)

async def explain_word(payload):
    return (await _post("/story/word-meaning", payload)).get("definition", "")

async def explain_story_choices(payload):
    return await _post("/story/psych", payload)

async def discover_characters(payload):
    # The live endpoint requires an active story ID. Saved stories use their text.
    try:
        return await _post("/story/characters", payload)
    except ColabStoryError:
        if not str(payload.get("story_text") or "").strip():
            raise
        return await _extract_saved_characters(payload)

async def chat_with_character(payload):
    return await _post("/story/character-chat", payload)

async def _extract_saved_characters(payload):
    import json
    import re

    prompt = (
        "동화에 실제 등장한 인물만 추출하세요. JSON 객체만 반환하세요. "
        '형식은 {"characters":[{"name":"이름","role":"역할","personality":"성격",'
        '"greeting":"인사","avatar_emoji":"✨","gender":"unknown"}]} 입니다.\n'
        + str(payload.get("story_text") or "")[:12000]
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=15), follow_redirects=False) as client:
        key = os.getenv("QWEN_API_KEY", "").strip()
        if not key:
            raise ColabStoryError("저장 동화 인물 추출에는 DB 서버의 QWEN_API_KEY가 필요합니다.")
        try:
            response = await client.post(_base() + "/generate", headers={"X-API-Key": key},
                                         json={"prompt": prompt, "max_new_tokens": 1000})
            response.raise_for_status()
            text = response.json().get("text", "")
            decoder = json.JSONDecoder()
            for match in re.finditer(r"\{", text):
                try:
                    value, _ = decoder.raw_decode(text[match.start():])
                except ValueError:
                    continue
                if isinstance(value, dict) and isinstance(value.get("characters"), list):
                    return value
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise ColabStoryError("저장 동화 등장인물 추출에 실패했습니다.") from exc
    raise ColabStoryError("등장인물 응답 형식이 올바르지 않습니다.")
