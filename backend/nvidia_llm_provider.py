"""Server-side NVIDIA NIM client and app story-generation tasks."""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from dotenv import load_dotenv


_BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(_BACKEND_DIR.parent / ".env")
load_dotenv(_BACKEND_DIR / ".env", override=True)


NVIDIA_API_KEY = (os.getenv("NVIDIA_API_KEY") or os.getenv("NVIDIA_NIM_API_KEY") or "").strip()
NVIDIA_LLM_API_URL = (
    os.getenv("NVIDIA_LLM_API_URL")
    or "https://integrate.api.nvidia.com/v1/chat/completions"
).strip()
NVIDIA_LLM_MODEL = os.getenv("NVIDIA_LLM_MODEL", "z-ai/glm-5.3-flash").strip()
NVIDIA_LLM_TIMEOUT_SECONDS = min(
    max(float(os.getenv("NVIDIA_LLM_TIMEOUT_SECONDS", "240")), 20.0), 900.0
)


class NvidiaLlmError(RuntimeError):
    pass


def llm_readiness() -> Dict[str, Any]:
    return {
        "provider": "nvidia-build",
        "model": NVIDIA_LLM_MODEL,
        "configured": bool(NVIDIA_API_KEY),
        "connection_check": "verified_on_generation",
        "configuration_error": None if NVIDIA_API_KEY else "DB 서버 .env에 NVIDIA_API_KEY를 설정해 주세요.",
    }


def _response_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return " ".join(response.text.split())[:400]
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            detail = error.get("message") or error.get("detail")
        else:
            detail = error or body.get("detail") or body.get("message")
        if detail:
            return " ".join(str(detail).split())[:400]
    return "NVIDIA NIM returned an error response."


async def complete_text(
    messages: List[Dict[str, str]], *, max_tokens: int = 1800, temperature: float = 0.65
) -> str:
    if not NVIDIA_API_KEY:
        raise NvidiaLlmError("DB 서버 .env에 NVIDIA_API_KEY가 설정되지 않았습니다.")
    payload = {
        "model": NVIDIA_LLM_MODEL,
        "messages": messages,
        "max_tokens": max(1, min(int(max_tokens), 8192)),
        "temperature": min(max(float(temperature), 0.0), 1.0),
        "stream": False,
        "reasoning_effort": "low",
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(NVIDIA_LLM_TIMEOUT_SECONDS, connect=20.0),
            follow_redirects=False,
        ) as client:
            response = await client.post(
                NVIDIA_LLM_API_URL,
                headers={
                    "Authorization": f"Bearer {NVIDIA_API_KEY}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.TimeoutException as exc:
        raise NvidiaLlmError("NVIDIA GLM 응답 시간이 초과됐습니다. 잠시 후 다시 시도해 주세요.") from exc
    except httpx.TransportError as exc:
        raise NvidiaLlmError("NVIDIA GLM API에 연결하지 못했습니다.") from exc
    if response.status_code >= 400:
        raise NvidiaLlmError(
            f"NVIDIA GLM 요청 실패 (HTTP {response.status_code}): {_response_detail(response)}"
        )
    try:
        content = response.json()["choices"][0]["message"].get("content")
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise NvidiaLlmError("NVIDIA GLM 응답 형식이 올바르지 않습니다.") from exc
    if isinstance(content, list):
        content = "".join(
            str(item.get("text", "")) for item in content if isinstance(item, dict)
        )
    text = str(content or "").strip()
    if not text:
        raise NvidiaLlmError("NVIDIA GLM이 빈 응답을 반환했습니다.")
    return text


def parse_json_object(text: str) -> Dict[str, Any]:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE)
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", cleaned):
        try:
            value, _ = decoder.raw_decode(cleaned[match.start():])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    raise NvidiaLlmError("NVIDIA GLM 응답에서 JSON 객체를 읽지 못했습니다.")


async def complete_json(
    system: str, user: str, *, max_tokens: int = 2200, temperature: float = 0.65
) -> Dict[str, Any]:
    text = await complete_text(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=temperature,
    )
    try:
        return parse_json_object(text)
    except NvidiaLlmError:
        repair = await complete_text(
            [
                {"role": "system", "content": "주어진 내용을 바꾸지 말고 유효한 JSON 객체 하나로만 변환하세요."},
                {"role": "user", "content": text[:12000]},
            ],
            max_tokens=max_tokens,
            temperature=0.1,
        )
        return parse_json_object(repair)


def _text(value: Any, limit: int = 4000) -> str:
    return " ".join(str(value or "").split())[:limit]


def _story_body(value: Any, limit: int = 18000) -> str:
    raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[\t ]+", " ", line).strip() for line in raw.split("\n")]
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return body[:limit]


def _dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _stage_text(data: Dict[str, Any], *, initial: bool) -> str:
    scene = data.get("scene") if isinstance(data.get("scene"), dict) else {}
    keys = ("story_text", "text", "content", "narrative") if initial else ("new_text", "story_text", "text", "content", "narrative")
    for source in (scene, data):
        for key in keys:
            value = _story_body(source.get(key), 12000)
            if value:
                return value
    raise NvidiaLlmError("NVIDIA GLM 응답에 동화 장면이 없습니다.")


def _choices(data: Dict[str, Any], *, completed: bool) -> List[str]:
    if completed:
        return []
    scene = data.get("scene") if isinstance(data.get("scene"), dict) else {}
    raw = data.get("choices") or scene.get("choices") or []
    result: List[str] = []
    if isinstance(raw, list):
        for item in raw:
            value = _text(item, 120)
            if len(value) >= 4 and value not in result:
                result.append(value)
            if len(result) == 3:
                break
    return result


def _normalize_cast(data: Dict[str, Any], context: Dict[str, Any]) -> Tuple[Dict[str, str], List[Dict[str, Any]], Dict[str, str]]:
    plan = _dict(data.get("story_plan"))
    raw_characters = data.get("characters") or plan.get("characters") or {}
    characters: Dict[str, str] = {}
    if isinstance(raw_characters, dict):
        for role, description in raw_characters.items():
            if isinstance(description, dict):
                name = _text(description.get("name"), 100)
                detail = _text(description.get("description") or description.get("appearance"), 500)
                characters[str(role)] = f"{name}: {detail}".strip(": ")
            else:
                characters[str(role)] = _text(description, 600)

    character_key = _text(context.get("character_key"), 100)
    character_name = _text(context.get("name"), 100)
    character_description = _text(context.get("description"), 500)
    if character_name:
        characters["hero"] = f"{character_name}: {character_description}".strip(": ")

    raw_cast = data.get("story_cast") or plan.get("story_cast") or []
    cast: List[Dict[str, Any]] = []
    if isinstance(raw_cast, list):
        for member in raw_cast[:12]:
            if not isinstance(member, dict):
                continue
            role = _text(member.get("role"), 60) or "character"
            name = _text(member.get("name"), 100)
            if not name:
                continue
            cast.append({
                "role": role,
                "name": character_name if character_name and role.lower() in {"hero", "protagonist", "주인공"} else name,
                "character_key": character_key if character_key and role.lower() in {"hero", "protagonist", "주인공"} else _text(member.get("character_key"), 100),
                "source_description": character_description if character_name and role.lower() in {"hero", "protagonist", "주인공"} else _text(member.get("source_description") or member.get("description"), 500),
            })
    if character_name and not any(str(member["role"]).lower() in {"hero", "protagonist", "주인공"} for member in cast):
        cast.insert(0, {
            "role": "hero",
            "name": character_name,
            "character_key": character_key,
            "source_description": character_description,
        })
    if not characters:
        characters = {str(member["role"]): str(member["name"]) for member in cast}
    overrides = _dict(data.get("character_overrides"))
    if character_key:
        overrides["hero"] = character_key
    return characters, cast, {str(key): str(value) for key, value in overrides.items()}


def _runtime_state(plan: Dict[str, Any], cast: List[Dict[str, Any]], stage: int) -> str:
    return json.dumps(
        {"version": 1, "provider": "nvidia-build", "model": NVIDIA_LLM_MODEL,
         "story_plan": plan, "story_cast": cast, "current_stage": stage},
        ensure_ascii=False,
        separators=(",", ":"),
    )


_STORY_SYSTEM = (
    "당신은 한국어 아동용 선택형 동화를 쓰는 작가입니다. 자연스러운 문장과 인과관계를 지키고, "
    "인물 이름·성격·외모·앞선 사건을 일관되게 유지하세요. 사용자의 선택 행동이 다음 장면의 원인과 결과로 "
    "실제로 드러나야 합니다. 폭력이나 공포는 아동에게 안전한 수준으로 표현하세요. 응답은 요청된 JSON 객체만 반환하세요."
)


async def generate_story_start(payload: Dict[str, Any]) -> Dict[str, Any]:
    context = _dict(payload.get("character_context"))
    supplied_cast = payload.get("story_cast") if isinstance(payload.get("story_cast"), list) else []
    overrides = _dict(payload.get("character_overrides"))
    prompt = _text(payload.get("prompt"), 3000)
    user = f"""
사용자 주제/요청: {prompt or '새로운 따뜻한 모험 동화'}
장르: {_text(payload.get('genre'), 80) or '판타지'}
독자: {_text(payload.get('age'), 80) or '어린이'}
선택된 주인공 정보: {json.dumps(context, ensure_ascii=False)}
추가 등장인물 정보: {json.dumps(supplied_cast, ensure_ascii=False)}
인물 고정값: {json.dumps(overrides, ensure_ascii=False)}

동화 전체의 기준이 되는 계획을 먼저 만들고 1단계 본문과 선택지를 작성하세요.
전체 계획은 정확히 8단계이며, 단계별 목표·사건·결과가 앞뒤로 연결되어야 합니다. 단계 역할은 발견/목표 설정, 단서 추적, 동료와 준비, 첫 위기, 갈등의 진짜 원인 발견, 해결 방법 선택, 갈등 해결, 귀환과 변화입니다. 표현과 사건은 주제에 맞게 자유롭게 구성하고 매번 같은 공주 구출 공식에 갇히지 마세요.
1단계 본문은 어린이가 읽기 좋은 자연스러운 한국어로 5~7개 문단, 대략 700~1100자 분량으로 풍부하게 쓰세요. 장면의 분위기와 주인공의 행동·대화, 사건을 알게 된 과정과 마음의 변화를 구체적으로 보여 주되 같은 내용을 되풀이하거나 뒤 단계의 사건을 미리 해결하지 마세요.
선택지는 서로 다른 행동·전략·관계 접근을 담은 3개를 만드세요. 선택지 문구는 짧고 실제로 아이가 고를 수 있는 행동으로 쓰세요.
주인공이 지정되어 있으면 그 인물의 이름과 묘사를 그대로 유지하고 다른 인물로 바꾸지 마세요.

JSON 객체의 최상위 키는 story_plan, story_cast, scene, choices입니다.
story_plan에는 title, lesson, characters, 정확히 8개의 stages를 넣으세요.
각 stage에는 stage, title, location, goal, event, obstacle, result, continuity가 필요합니다.
story_cast는 role, name, source_description, character_key를 가진 객체 배열입니다.
scene에는 story_text와 scene_contract(scene_goal, action, action_description, target, visual_anchor)를 넣으세요.
scene_contract.action은 battle, conversation, idle, interaction, investigate, journey, jump, magic, rescue, sit, stand, wave 중 하나의 짧은 동작 분류로 작성하세요. 구체적인 자연어 동작은 action_description과 scene_goal에 담으세요.
choices는 한국어 행동 문장 3개의 배열입니다.
"""
    data = await complete_json(_STORY_SYSTEM, user, max_tokens=5200, temperature=0.72)
    plan = _dict(data.get("story_plan"))
    if not plan:
        plan = {"title": _text(data.get("title"), 180) or prompt, "stages": data.get("stages", [])}
    plan.setdefault("title", _text(data.get("title"), 180) or prompt or "새로운 동화")
    plan.setdefault("stages", [])
    characters, cast, character_overrides = _normalize_cast(data, context)
    text = _stage_text(data, initial=True)
    choices = _choices(data, completed=False)
    if len(choices) < 3:
        repair = await complete_json(
            _STORY_SYSTEM,
            "다음 장면에 이어질 서로 다른 행동 선택지 3개를 한국어 JSON으로 작성하세요. "
            "출력 형식은 {\"choices\":[\"...\",\"...\",\"...\"]}입니다.\n"
            + json.dumps({"scene": text[-2500:], "stage_plan": (plan.get("stages") or [{}])[0]}, ensure_ascii=False),
            max_tokens=500,
            temperature=0.75,
        )
        choices = _choices(repair, completed=False)
    raw_scene = _dict(data.get("scene"))
    scene_contract = _dict(raw_scene.get("scene_contract")) or _dict(data.get("scene_contract"))
    return {
        "story_id": f"glm_{uuid.uuid4().hex}",
        "title": plan["title"],
        "story_text": text,
        "chapter": 1,
        "completed": False,
        "choices": choices,
        "choice_emotions": [],
        "emotion_scoring_enabled": False,
        "story_emotion": None,
        "selected_choice_emotion": None,
        "characters": characters,
        "story_cast": cast,
        "character_overrides": character_overrides,
        "story_plan": plan,
        "scene_contract": scene_contract,
        "runtime_state": _runtime_state(plan, cast, 1),
        "llm_provider": "nvidia-build",
        "llm_model": NVIDIA_LLM_MODEL,
    }


async def generate_story_continue(payload: Dict[str, Any]) -> Dict[str, Any]:
    state_raw = payload.get("runtime_state")
    state: Dict[str, Any] = {}
    if isinstance(state_raw, str):
        try:
            decoded = json.loads(state_raw)
            state = decoded if isinstance(decoded, dict) else {}
        except ValueError:
            pass
    recovery = _dict(payload.get("recovery_context"))
    plan = _dict(state.get("story_plan") or recovery.get("plan"))
    scenes = recovery.get("scenes") if isinstance(recovery.get("scenes"), list) else []
    current_stage = max(int(state.get("current_stage") or len(scenes) or 1) + 1, len(scenes) + 1)
    current_stage = min(max(current_stage, 2), 8)
    plan_stages = plan.get("stages") if isinstance(plan.get("stages"), list) else []
    stage_plan = next(
        (item for item in plan_stages if isinstance(item, dict) and int(item.get("stage", 0) or 0) == current_stage),
        plan_stages[current_stage - 1] if len(plan_stages) >= current_stage and isinstance(plan_stages[current_stage - 1], dict) else {},
    )
    cast = state.get("story_cast") if isinstance(state.get("story_cast"), list) else recovery.get("story_cast", [])
    context = _dict(payload.get("character_context"))
    story_so_far = _story_body(payload.get("story_so_far"), 18000)
    selected_choice = _text(payload.get("choice"), 500)
    previous_contract = _dict(payload.get("previous_scene_contract"))
    user = f"""
동화 전체 계획: {json.dumps(plan, ensure_ascii=False)}
이번 단계 계획: {json.dumps(stage_plan, ensure_ascii=False)}
확정 등장인물: {json.dumps(cast, ensure_ascii=False)}
주인공 고정 정보: {json.dumps(context, ensure_ascii=False)}
장르/독자: {_text(payload.get('genre'), 80)} / {_text(payload.get('age'), 80)}
지금까지의 이야기: {story_so_far}
직전 장면 시각 정보: {json.dumps(previous_contract, ensure_ascii=False)}
아이가 고른 행동: {selected_choice}
현재 단계: {current_stage}/8

이번 장면은 아이가 고른 행동이 실제로 일으킨 결과에서 시작해야 합니다. 선택을 무시하거나 단순히 언급만 하지 말고, 그 행동이 새 단서·관계 변화·위기·해결의 원인으로 작동하게 하세요. 기존 사건과 인물 성격을 바꾸지 말고 이전 장면을 반복하지 마세요.
이번 단계 본문은 자연스러운 한국어로 5~7개 문단, 대략 700~1100자 분량을 목표로 쓰세요. 행동과 대화, 배경과 감정의 변화를 구체적으로 보여 주고 사건이 원인과 결과로 이어지게 하세요. 분량을 채우기 위한 반복이나 뒤 단계 사건의 성급한 해결은 피하세요.
8단계라면 갈등을 마무리하고 귀환/변화를 보여주며 choices는 빈 배열로 반환하세요. 2~7단계는 다음 장면의 서로 다른 행동 선택지 3개를 반환하세요.

출력 JSON: {{"new_text":"이번 단계 본문","choices":["...","...","..."],"scene_contract":{{"scene_goal":"...","action":"대표 동작 분류","action_description":"장면의 구체적인 자연어 행동","target":"...","visual_anchor":"..."}}}}
"""
    data = await complete_json(_STORY_SYSTEM, user, max_tokens=3400, temperature=0.72)
    text = _stage_text(data, initial=False)
    completed = current_stage >= 8
    choices = _choices(data, completed=completed)
    if not completed and len(choices) < 3:
        repair = await complete_json(
            _STORY_SYSTEM,
            "이 장면에 이어질 서로 다른 행동 선택지 3개만 JSON으로 만드세요. "
            "출력 형식은 {\"choices\":[\"...\",\"...\",\"...\"]}입니다.\n"
            + json.dumps({"scene": text[-2500:], "next_goal": stage_plan}, ensure_ascii=False),
            max_tokens=500,
            temperature=0.75,
        )
        choices = _choices(repair, completed=False)
    return {
        "story_id": _text(payload.get("story_id"), 128),
        "new_text": text,
        "chapter": current_stage,
        "completed": completed,
        "choices": choices,
        "choice_emotions": [],
        "emotion_scoring_enabled": False,
        "story_emotion": None,
        "selected_choice_emotion": None,
        "scene_contract": _dict(data.get("scene_contract")),
        "runtime_state": _runtime_state(plan, cast if isinstance(cast, list) else [], current_stage),
        "llm_provider": "nvidia-build",
        "llm_model": NVIDIA_LLM_MODEL,
    }


async def explain_story_choices(payload: Dict[str, Any]) -> Dict[str, Any]:
    report = _dict(payload.get("classifier_report"))
    has_scores = bool(report.get("items"))
    user = f"""
동화 제목: {_text(payload.get('story_title'), 300)}
완결 여부: {bool(payload.get('completed'))}
동화 맥락: {json.dumps(payload.get('story_context') or {}, ensure_ascii=False)[:15000]}
아이가 고른 행동: {json.dumps(payload.get('choices_made') or [], ensure_ascii=False)}
선택 문장 분류 결과(문장 정서 추정치, 진단 아님): {json.dumps(report, ensure_ascii=False)[:5000]}

아동 심리상담 전문가처럼 단정하거나 진단하지 말고, 보호자가 아이와 대화할 수 있도록 구체적이고 따뜻하게 해설하세요. 각 선택을 동화 속 상황과 연결하고, 선택 데이터가 적다면 그 한계를 자연스럽게 설명하세요. 점수 자체를 아이의 성격으로 해석하지 마세요.
JSON 객체의 키는 type, description, dominant_emotions, choice_insights, caregiver_prompts, analysis_caution, analysis_source, classifier_report_used입니다.
classifier_report_used 값은 {str(has_scores).lower()}로 설정하세요. choice_insights는 step과 analysis를 담은 객체 배열, caregiver_prompts는 열린 질문 배열입니다.
"""
    data = await complete_json(
        "당신은 아동 발달을 존중하는 상담 글 작성자입니다. 의학적 진단·성격 판정은 하지 않습니다. JSON만 반환하세요.",
        user,
        max_tokens=1800,
        temperature=0.45,
    )
    data["analysis_source"] = "nvidia-glm-5.3-flash"
    data["classifier_report_used"] = has_scores
    data.setdefault("type", "동화 속 선택 돌아보기")
    data.setdefault("analysis_caution", "실제 심리 진단이 아니라 동화 속 선택을 함께 돌아보는 참고 자료입니다.")
    return data


async def explain_word(payload: Dict[str, Any]) -> str:
    user = (
        f"초등학생에게 설명할 단어: {_text(payload.get('word'), 100)}\n"
        f"문장 속 쓰임: {_text(payload.get('sentence'), 500)}\n"
        f"독자: {_text(payload.get('age'), 50)}\n"
        "뜻을 쉬운 한국어 한두 문장으로 설명하고, 주변 조사나 어미를 단어에 포함하지 마세요."
    )
    return (await complete_text(
        [{"role": "system", "content": "어린이 국어사전 편집자처럼 짧고 정확하게 답하세요."}, {"role": "user", "content": user}],
        max_tokens=400,
        temperature=0.2,
    )).strip()


async def discover_characters(payload: Dict[str, Any]) -> Dict[str, Any]:
    data = await complete_json(
        "동화 내용에 실제 등장하는 인물만 JSON으로 추출하세요. 등장하지 않은 인물은 만들지 마세요.",
        f"제목: {_text(payload.get('story_title'), 300)}\n본문: {_text(payload.get('story_text'), 12000)}\n"
        "출력: {\"characters\":[{\"name\":\"이름\",\"role\":\"역할\",\"personality\":\"성격\",\"greeting\":\"첫 인사\",\"avatar_emoji\":\"이모지\",\"gender\":\"unknown|female|male\"}]}",
        max_tokens=1000,
        temperature=0.35,
    )
    characters = data.get("characters") if isinstance(data.get("characters"), list) else []
    normalized = []
    for item in characters[:12]:
        if not isinstance(item, dict) or not _text(item.get("name"), 100):
            continue
        normalized.append({
            "name": _text(item.get("name"), 100),
            "role": _text(item.get("role"), 100) or "동화 속 친구",
            "personality": _text(item.get("personality"), 300) or "따뜻하고 다정해요",
            "greeting": _text(item.get("greeting"), 300),
            "avatar_emoji": _text(item.get("avatar_emoji"), 8) or "✨",
            "gender": _text(item.get("gender"), 20) or "unknown",
        })
    if not normalized:
        raise NvidiaLlmError("동화에서 대화할 등장인물을 찾지 못했습니다.")
    return {"characters": normalized}


async def chat_with_character(payload: Dict[str, Any]) -> Dict[str, Any]:
    character = _dict(payload.get("character"))
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    history = []
    for item in messages[-12:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role in {"user", "assistant", "character"}:
            history.append({
                "role": "assistant" if role == "character" else role,
                "content": _text(item.get("content") or item.get("text"), 1000),
            })
    system = (
        "당신은 지금부터 지정된 동화 캐릭터입니다. 동화의 사건과 결말을 알고 있지만 동화 밖의 사실을 꾸며내지 않습니다. "
        "어린이에게 따뜻하고 자연스러운 한국어로 짧게 답하고, 사용자의 질문을 무시하지 마세요. 캐릭터가 모르는 정보는 솔직히 말합니다."
    )
    context = f"제목: {_text(payload.get('story_title'), 300)}\n본문: {_text(payload.get('story_text'), 12000)}\n캐릭터: {json.dumps(character, ensure_ascii=False)}\n대화 상대 이름: {_text(payload.get('user_name'), 80)}"
    conversation = [{"role": "system", "content": system + "\n\n동화 맥락:\n" + context}]
    conversation.extend(history)
    conversation.append({"role": "user", "content": _text(payload.get("user_message"), 1000)})
    reply = await complete_text(conversation, max_tokens=500, temperature=0.6)
    return {"reply": reply, "provider": "nvidia-build", "model": NVIDIA_LLM_MODEL}
