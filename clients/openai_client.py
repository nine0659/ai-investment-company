import logging
from collections.abc import Generator
from config.settings import (
    OPENAI_API_KEY, OPENAI_MODEL, OPENAI_MODEL_CEO,
    OPENROUTER_API_KEY, OPENROUTER_MODEL, OPENROUTER_MODEL_CEO, OPENROUTER_MODEL_REVIEW,
)
from clients.langfuse_client import langfuse_configured

logger = logging.getLogger(__name__)

# Langfuse 설정 시에만 드롭인 래퍼(langfuse.openai.OpenAI)로 교체 — 같은
# openai.OpenAI 인터페이스에 호출마다 프롬프트·토큰·비용을 자동 트레이스한다.
# 미설정이거나 임포트 실패 시 기존 openai.OpenAI 그대로 (동작 변화 없음).
try:
    if langfuse_configured():
        from langfuse.openai import OpenAI
    else:
        from openai import OpenAI
except Exception as e:
    logger.warning("[Langfuse] openai 드롭인 로드 실패, 기본 클라이언트로 진행: %s", e)
    from openai import OpenAI

_client: OpenAI | None = None
_fallback_client: OpenAI | None = None


def get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=OPENAI_API_KEY)
    return _client


def get_fallback_client() -> OpenAI | None:
    """OPENROUTER_API_KEY 미설정 시 None — 폴백 없이 기존 동작 유지."""
    global _fallback_client
    if not OPENROUTER_API_KEY:
        return None
    if _fallback_client is None:
        _fallback_client = OpenAI(
            api_key=OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
        )
    return _fallback_client


def chat_ceo(system: str, user: str, max_tokens: int = 2000) -> str:
    """CEO 전용 — OPENAI_MODEL_CEO 사용 (기본: gpt-4o)"""
    return chat(
        system, user,
        model=OPENAI_MODEL_CEO,
        fallback_model=OPENROUTER_MODEL_CEO,
        max_tokens=max_tokens,
    )


def chat(
    system: str,
    user: str,
    model: str | None = None,
    fallback_model: str | None = None,
    max_tokens: int = 2000,
) -> str:
    messages = [
        {"role": "system", "content": system},
        {"role": "user",   "content": user},
    ]
    try:
        resp = get_client().chat.completions.create(
            model=model or OPENAI_MODEL,
            messages=messages,
            max_tokens=max_tokens,
            temperature=0.3,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        fallback = get_fallback_client()
        if fallback is None:
            raise
        logger.warning("[OpenAI] 호출 실패, OpenRouter로 폴백: %s", e)
        resp = fallback.chat.completions.create(
            model=fallback_model or OPENROUTER_MODEL,
            messages=messages,
            max_tokens=max_tokens,
            temperature=0.3,
        )
        return resp.choices[0].message.content.strip()


def chat_pinned(system: str, user: str, model: str, max_tokens: int = 2000, temperature: float = 0.3) -> str:
    """정해진 모델 하나로만 호출(다른 모델로 넘기지 않음). "제공자/모델"이면 OpenRouter, 아니면 OpenAI.
    실패는 예외로 올린다 — 호출부가 '판단 불가'로 기록한다(AI 투자운영사, 2026-12-23)."""
    client = get_fallback_client() if "/" in model else get_client()
    if client is None:
        raise RuntimeError(f"{model} 호출용 API 키 없음")
    resp = client.chat.completions.create(
        model=model, messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=max_tokens, temperature=temperature)
    return (resp.choices[0].message.content or "").strip()


def chat_vision(system: str, user_text: str, image_b64: str, mime: str = "image/jpeg",
                max_tokens: int = 1200) -> str:
    """이미지 + 텍스트 → 텍스트. 주 모델(OpenAI) 실패 시 OpenRouter(비전 지원 모델)로 폴백.
    이미지 내용은 로그에 남기지 않는다(계좌 화면일 수 있음)."""
    msgs = [{"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}}]}]
    try:
        resp = get_client().chat.completions.create(
            model=OPENAI_MODEL, messages=msgs, max_tokens=max_tokens, temperature=0)
        return (resp.choices[0].message.content or "").strip()
    except Exception as e:
        fb = get_fallback_client()
        if fb is None:
            raise
        logger.warning("[비전] 주 모델 실패, OpenRouter 폴백: %s", type(e).__name__)
        resp = fb.chat.completions.create(
            model=OPENROUTER_MODEL_REVIEW or OPENROUTER_MODEL, messages=msgs,
            max_tokens=max_tokens, temperature=0)
        return (resp.choices[0].message.content or "").strip()


def chat_independent(system: str, user: str, max_tokens: int = 800) -> str:
    """주 모델과 다른 계열 모델(OpenRouter)로 독립 검토. 못 쓰면 주 모델로 폴백.

    같은 모델이 쓰고 같은 모델이 채점하면 편향이 그대로 공유된다. 토론 판정·복기·원인 조사처럼
    '남의 판단을 평가'하는 호출에 쓴다. 폴백 시에도 예외 없이 동작해 파이프라인을 막지 않는다.
    """
    fb = get_fallback_client()
    if fb is not None and OPENROUTER_MODEL_REVIEW:
        try:
            resp = fb.chat.completions.create(
                model=OPENROUTER_MODEL_REVIEW,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                max_tokens=max_tokens, temperature=0.3)
            out = (resp.choices[0].message.content or "").strip()
            if out:
                return out
        except Exception as e:
            logger.warning("[독립검토] %s 호출 실패, 주 모델로 폴백: %s", OPENROUTER_MODEL_REVIEW, e)
    return chat(system, user, max_tokens=max_tokens)


def chat_stream(
    system: str,
    user: str,
    history: list[dict] | None = None,
    model: str | None = None,
    max_tokens: int = 3000,
) -> Generator[str, None, None]:
    """텍스트 청크를 yield 하는 스트리밍 버전.
    history: [{"role": "user"|"assistant", "content": "..."}, ...]
    """
    messages = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": user})

    try:
        stream = get_client().chat.completions.create(
            model=model or OPENAI_MODEL,
            messages=messages,
            max_tokens=max_tokens,
            temperature=0.4,
            stream=True,
        )
    except Exception as e:
        fallback = get_fallback_client()
        if fallback is None:
            raise
        logger.warning("[OpenAI] 스트리밍 호출 실패, OpenRouter로 폴백: %s", e)
        stream = fallback.chat.completions.create(
            model=OPENROUTER_MODEL,
            messages=messages,
            max_tokens=max_tokens,
            temperature=0.4,
            stream=True,
        )

    for chunk in stream:
        delta = chunk.choices[0].delta.content
        if delta:
            yield delta
