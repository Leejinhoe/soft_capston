"""Optional, local dialogue-emotion classifier for story text, not child diagnosis."""

import json
import os
import shutil
import sys
import threading
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / 'output/emotion_training/korean-dialogue-emotion-v1.zip'
MODEL_DIR = ROOT / 'output/emotion_training/runtime-v1'
_classifier = None
_lock = threading.Lock()
_worker_lock = threading.Lock()


def _model_files():
    required = ('model.safetensors', 'config.json', 'emotion_settings.json',
                'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json', 'vocab.txt')
    if all((MODEL_DIR / name).is_file() for name in required):
        return MODEL_DIR
    if not ARCHIVE.is_file():
        raise RuntimeError('학습된 감정 분류 모델 파일을 찾을 수 없습니다.')
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(ARCHIVE) as archive:
        for name in required:
            destination = MODEL_DIR / name
            if not destination.exists():
                temporary = destination.with_suffix(destination.suffix + '.tmp')
                with archive.open('korean-dialogue-emotion-v1/' + name) as source, temporary.open('wb') as target:
                    shutil.copyfileobj(source, target)
                temporary.replace(destination)
    return MODEL_DIR


def _get_classifier():
    global _classifier
    with _lock:
        if _classifier is None:
            os.environ.setdefault('USE_TF', '0')
            os.environ.setdefault('USE_FLAX', '0')
            import torch
            from transformers import AutoModelForSequenceClassification, AutoTokenizer
            path = _model_files()
            settings = json.loads((path / 'emotion_settings.json').read_text(encoding='utf-8'))
            tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
            model = AutoModelForSequenceClassification.from_pretrained(path, local_files_only=True).eval()
            _classifier = (torch, tokenizer, model, settings)
        return _classifier


def _infer_choices(scenes):
    torch, tokenizer, model, settings = _get_classifier()
    scenes = sorted(scenes, key=lambda scene: scene.get('step_number', 0))
    rows = []
    with _lock, torch.inference_mode():
        for index, scene in enumerate(scenes):
            text = str(scene.get('user_choice') or scene.get('choice_made') or '').strip()
            if not text:
                continue
            context = str(scenes[index - 1].get('content') or '') if index else ''
            target = tokenizer.encode(text, add_special_tokens=False)
            available = settings['max_length'] - tokenizer.num_special_tokens_to_add(pair=True)
            target_truncated = len(target) > available
            target = target[:available]
            budget = available - len(target)
            previous = tokenizer.encode(context, add_special_tokens=False)[-budget:] if budget > 0 else []
            encoded = tokenizer.prepare_for_model(previous, target, add_special_tokens=True,
                                                  return_attention_mask=True, return_token_type_ids=False)
            batch = {key: torch.tensor([value]) for key, value in encoded.items()}
            logits = model(**batch).logits.float() / settings['temperature']
            probs = torch.softmax(logits, dim=-1)[0].tolist()
            best = max(range(len(probs)), key=probs.__getitem__)
            accepted = probs[best] >= settings['abstention_threshold'] and not target_truncated
            rows.append({'step': scene.get('step_number', index + 1) - 1,
                         'label': settings['labels'][best] if accepted else None,
                         'status': 'classified' if accepted else 'uncertain',
                         'scores': dict(zip(settings['labels'], probs))})
    return {'model': '한국어 대화 감정분류 v1 (KLUE-RoBERTa)', 'items': rows,
            'scope': '선택 문장에 표현된 감정의 모델 추정이며 아이의 실제 감정이나 심리 상태가 아닙니다. 동화 선택지에 대한 성능은 검증되지 않았습니다.'}


def analyze_choices(scenes):
    import httpx
    from urllib.parse import urlparse

    base = (os.getenv('AI_API_BASE_URL') or '').strip().rstrip('/')
    parsed = urlparse(base)
    if not (parsed.scheme == 'https' or
            (parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1', 'localhost'})):
        raise RuntimeError('안전한 통합 AI 서버 주소가 설정되지 않았습니다.')
    payload = [{'step_number': scene.get('step_number', 0),
                'content': str(scene.get('content') or '')[:12000],
                'user_choice': str(scene.get('user_choice') or scene.get('choice_made') or '')[:1000]}
               for scene in scenes]
    with _worker_lock:
        response = httpx.post(base + '/story/emotion-analysis', json={'scenes': payload},
                              timeout=180, follow_redirects=False)
        response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or not isinstance(result.get('items'), list):
        raise ValueError('감정 분석 서버의 응답 형식이 올바르지 않습니다.')
    return result


if __name__ == '__main__' and '--worker' in sys.argv:
    print(json.dumps(_infer_choices(json.load(sys.stdin)), ensure_ascii=False))
