"""
Intelligent Multi-Model Router — LEARN.GPT Platform
====================================================
Primary Engine  : Google Gemini (gemini-2.0-flash / gemini-2.5-flash-lite)
Vision / OCR    : Gemini multimodal (inline image_data)
Image Gen       : Gemini image model → HuggingFace FLUX → Pollinations (free fallback chain)
Groq Fallback   : llama-3.3-70b via AsyncGroq — auto-activates on Gemini 429
Auto-Recovery   : QuotaCircuitBreaker resets when Gemini quota window expires

Intent routing (no manual model selection needed):
  IMAGE_GEN     → /image, draw, generate image, create an image, paint, illustrate …
  OCR_VISION    → image_data attached OR read/extract/describe/ocr keywords
  DIAGRAM       → diagram, flowchart, visualize, show how X works → text + inline image
  TEXT (default)→ Gemini streaming → Groq fallback on 429
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import re
import time
import urllib.parse
from typing import AsyncGenerator, Dict, Any, List, Optional, Tuple

import aiohttp
from groq import AsyncGroq

from server.app.core.config import settings

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Real Gemini models confirmed working — ordered primary → fallback
GEMINI_TEXT_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.8-flash"]
GEMINI_IMAGE_MODELS = ["gemini-2.5-flash-image", "gemini-3.1-flash-image"]

# Groq confirmed working models — automatic failover chain
GROQ_TEXT_MODELS = ["openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b", "allam-2-7b"]
GROQ_FALLBACK_MODEL = "qwen/qwen3.8-27b"

IMAGE_GEN_TRIGGERS = (
    "/image", "generate image", "draw ", "create an image", "generate an image",
    "paint ", "illustrate ", "make an image", "make image", "show image of",
    "picture of", "photo of"
)
OCR_TRIGGERS = (
    "read this image", "extract text", "what does this image say", "ocr",
    "transcribe this", "read the image", "describe this image", "what is in the image",
    "what's in the image", "analyze this image", "read image", "scan this"
)
DIAGRAM_TRIGGERS = (
    "diagram", "flowchart", "visualize", "show how", "architecture diagram",
    "draw a diagram", "create a diagram", "make a diagram"
)


# ---------------------------------------------------------------------------
# Quota Circuit Breaker  (in-memory; resets on process restart)
# ---------------------------------------------------------------------------

class QuotaCircuitBreaker:
    def __init__(self):
        self._blocked_until: Optional[float] = None  # epoch seconds

    def gemini_available(self) -> bool:
        if self._blocked_until is None:
            return True
        if time.time() >= self._blocked_until:
            self._blocked_until = None   # auto-recover
            return True
        return False

    def report_429(self, retry_after_seconds: int = 60):
        self._blocked_until = time.time() + retry_after_seconds

    @property
    def seconds_remaining(self) -> int:
        if self._blocked_until is None:
            return 0
        remaining = self._blocked_until - time.time()
        return max(0, int(remaining))


# ---------------------------------------------------------------------------
# Intent Detection
# ---------------------------------------------------------------------------

IMAGE_INTENT_PATTERN = re.compile(
    r'(\b(generate|create|make|draw|paint|render|show|give|produce|sketch|illustrate|design)\b.*?\b(image|picture|photo|photograph|drawing|illustration|sketch|portrait|wallpaper|artwork|poster|logo|banner|scene|visual)\b)'
    r'|(\b(image|picture|photo|photograph|drawing|illustration|sketch|portrait|wallpaper|artwork|poster)\b\s+(of|for|showing|about|depicting)\b)'
    r'|^(\s*)(/image|/draw|/img|/paint)\b'
    r'|\b(draw|paint|illustrate|sketch)\s+(a|an|the|me|some)?\s*[a-zA-Z]'
    r'|\b(generate|create|make|render)\s+(a|an|the|me\s+a|me\s+an)?\s*(?!code\b|script\b|program\b|function\b|class\b|quiz\b|test\b|plan\b|table\b|list\b|summary\b|essay\b|story\b|poem\b|email\b|letter\b|report\b|query\b|sql\b|json\b|xml\b|html\b|css\b|api\b|app\b|application\b|website\b|webpage\b|password\b|title\b|response\b|explanation\b|question\b|questions\b|example\b|tutorial\b|roadmap\b|schedule\b|resume\b|cv\b|file\b|document\b|pdf\b|presentation\b|account\b|database\b|server\b|endpoint\b|regex\b|algorithm\b|loop\b|array\b|object\b|component\b|hook\b|route\b|pipeline\b|workflow\b|chart\b|graph\b|mermaid\b|flowchart\b)(mountain|cat|dog|horse|tiger|lion|bird|fish|animal|dragon|landscape|sunset|sunrise|car|vehicle|robot|cyborg|avatar|character|warrior|knight|king|queen|kingdom|castle|palace|battle|war|scenery|ocean|beach|forest|jungle|river|waterfall|skyline|city|cyberpunk|futuristic|space|galaxy|planet|astronaut|tree|flower|person|girl|boy|man|woman|building|house|temple|nature|art|monster|creature|sword|island|desert|snow|rain)\b'
    r'|\b[a-zA-Z0-9_-]+\s+(image|picture|photo|illustration|drawing|wallpaper)\b',
    re.IGNORECASE
)

def _detect_intent(messages: List[Dict[str, Any]], has_image_data: bool = False) -> str:
    """Returns one of: IMAGE_GEN | OCR_VISION | DIAGRAM | TEXT"""
    if has_image_data:
        return "OCR_VISION"

    last_content = ""
    for m in reversed(messages):
        content = m.get("content", "")
        if isinstance(content, str):
            last_content = content
            break
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    last_content = part.get("text", "")
                    break
            break

    lower = last_content.lower().strip()

    # Check image generation first (highest priority regex & keyword match)
    if IMAGE_INTENT_PATTERN.search(lower) or any(lower.startswith(t) or t.strip() in lower for t in IMAGE_GEN_TRIGGERS):
        return "IMAGE_GEN"

    # OCR / vision keywords
    if any(t in lower for t in OCR_TRIGGERS):
        return "OCR_VISION"

    return "TEXT"


def _extract_image_prompt(text: str) -> str:
    """Cleanly strip command prefixes or conversational wrappers, returning the raw prompt."""
    cleaned = re.sub(
        r'^(can you |please |could you |would you |i want you to |i want to |i need to )?'
        r'(/image|/draw|/img|/paint|'
        r'(generate|create|make|render|produce|design|draw|paint|sketch|illustrate|show(\s+me)?|give(\s+me)?)'
        r'(\s+(me))?'
        r'(\s+(a|an|the|some))?'
        r'(\s+(high[- ]res(olution)?|photorealistic|realistic|detailed|beautiful|cool|nice|4k|8k|hd|ai))?'
        r'\s+(image|picture|photo|photograph|drawing|illustration|sketch|portrait|wallpaper|artwork|poster|visual)'
        r'(\s+(of|for|showing|about|depicting))?|'
        r'(generate|create|make|render|draw|paint|sketch|illustrate)(\s+me)?(\s+(a|an))?|'
        r'(image|picture|photo|photograph|illustration|drawing)\s+(of|for|showing|about|depicting))\s*',
        '',
        text.strip(),
        flags=re.IGNORECASE
    ).strip()
    # Strip leftover leading prepositions like "/IMAGE OF MOUNTAIN" -> "MOUNTAIN"
    cleaned = re.sub(r'^(of|for|about|showing|depicting)\s+', '', cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r'\s+(image|picture|photo|illustration|drawing)$', '', cleaned, flags=re.IGNORECASE).strip()
    return cleaned if cleaned else text.strip()


def _extract_retry_seconds(error: Exception) -> int:
    """Parse retry-after seconds from Gemini 429 error message."""
    msg = str(error)
    # Look for retryDelay patterns like "retryDelay":"30s" or "retry_after: 60"
    match = re.search(r'retryDelay["\s:]+(\d+)', msg)
    if match:
        return int(match.group(1))
    match = re.search(r'retry.after["\s:]+(\d+)', msg, re.IGNORECASE)
    if match:
        return int(match.group(1))
    return 60  # safe default


# ---------------------------------------------------------------------------
# Image Generation Helpers
# ---------------------------------------------------------------------------

async def _generate_gemini_image(prompt: str, gemini_api_key: str) -> Tuple[Optional[str], Optional[str]]:
    """Try Gemini image generation models. Returns (data_uri, error_reason)."""
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_api_key)

        for model_name in GEMINI_IMAGE_MODELS:
            try:
                response = await asyncio.get_event_loop().run_in_executor(
                    None,
                    lambda m=model_name: client.models.generate_content(
                        model=m,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            response_modalities=["TEXT", "IMAGE"]
                        )
                    )
                )
                for part in response.candidates[0].content.parts:
                    if hasattr(part, "inline_data") and part.inline_data:
                        b64 = base64.b64encode(part.inline_data.data).decode("utf-8")
                        mime = part.inline_data.mime_type or "image/png"
                        return f"data:{mime};base64,{b64}", None
            except Exception as model_err:
                err_str = str(model_err)
                if "limit: 0" in err_str or "quota" in err_str.lower():
                    return None, "Gemini image quota = 0 on this free tier (requires linked billing profile)."
                if "429" in err_str:
                    return None, f"Gemini image rate-limited: {err_str}"
                continue

        return None, "No Gemini image model returned an image part."
    except Exception as e:
        return None, str(e)


HF_IMAGE_API = "https://api-inference.huggingface.co/models/black-forest-labs/FLUX.1-schnell"


async def _generate_hf_image(prompt: str, hf_token: str) -> Optional[str]:
    """HuggingFace FLUX.1-schnell — secondary free generator."""
    headers = {"Authorization": f"Bearer {hf_token}"}
    payload = {"inputs": prompt, "parameters": {"num_inference_steps": 4}}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                HF_IMAGE_API, json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=60)
            ) as resp:
                if resp.status == 200:
                    image_bytes = await resp.read()
                    b64 = base64.b64encode(image_bytes).decode("utf-8")
                    return f"data:image/jpeg;base64,{b64}"
                return None
    except Exception:
        return None


GENERATED_IMAGES_DIR = os.path.join("data", "generated_images")
FLUX_SPACE_BASE = "https://black-forest-labs-flux-1-schnell.hf.space"


def _brand_and_persist_image(
    raw_image_bytes: bytes,
    crop_provider_bottom: bool = False,
) -> Tuple[str, str]:
    """
    Takes raw image bytes, optionally crops bottom provider watermark (48px),
    permanently composites the official LEARN.GPT watermark pill in the bottom-right corner,
    saves to disk under data/generated_images/<uuid>.jpg, and returns:
      (public_api_path, data_uri)
    """
    import io
    import uuid
    from PIL import Image, ImageDraw, ImageFont

    im = Image.open(io.BytesIO(raw_image_bytes)).convert("RGBA")
    w, h = im.size

    # 1. Physically slice off bottom 48px when image comes from Pollinations
    if crop_provider_bottom and h > 140:
        im = im.crop((0, 0, w, h - 48))
        w, h = im.size

    # 2. Composite the official LEARN.GPT watermark pill in the bottom-right corner
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    badge_w = 168
    badge_h = 36
    margin = max(14, int(min(w, h) * 0.018))
    x1 = w - badge_w - margin
    y1 = h - badge_h - margin
    x2 = w - margin
    y2 = h - margin

    # Sleek dark-slate glassmorphism pill
    draw.rounded_rectangle(
        [x1, y1, x2, y2],
        radius=18,
        fill=(15, 23, 42, 228),
        outline=(255, 255, 255, 70),
        width=1,
    )
    # Brand gradient-inspired dual-ring icon
    draw.rounded_rectangle([x1 + 10, y1 + 8, x1 + 30, y1 + 28], radius=6, fill=(99, 102, 241, 255))
    draw.line([(x1 + 16, y1 + 13), (x1 + 16, y1 + 23), (x1 + 24, y1 + 23)], fill=(255, 255, 255, 255), width=2)
    draw.ellipse([x1 + 22, y1 + 12, x1 + 26, y1 + 16], fill=(6, 182, 212, 255))

    try:
        font = ImageFont.load_default(size=13)
    except TypeError:
        font = ImageFont.load_default()
    draw.text((x1 + 38, y1 + 11), "LEARN.GPT", fill=(255, 255, 255, 255), font=font)

    combined = Image.alpha_composite(im, overlay).convert("RGB")
    out_buf = io.BytesIO()
    combined.save(out_buf, format="JPEG", quality=94)
    final_bytes = out_buf.getvalue()

    os.makedirs(GENERATED_IMAGES_DIR, exist_ok=True)
    img_filename = f"learngpt_{uuid.uuid4().hex[:16]}.jpg"
    img_path = os.path.join(GENERATED_IMAGES_DIR, img_filename)
    with open(img_path, "wb") as f:
        f.write(final_bytes)

    b64 = base64.b64encode(final_bytes).decode("utf-8")
    return f"/api/v1/images/{img_filename}", f"data:image/jpeg;base64,{b64}"


async def _generate_flux_space_bytes(prompt: str) -> Optional[bytes]:
    """
    Zero-key, zero-watermark 1024x1024 FLUX.1-schnell generation via official Gradio Space API.
    Completes in ~4-7 seconds without IP cooldowns.
    """
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    payload = {
        "data": [prompt, 0, True, 1024, 1024, 4]
    }
    try:
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.post(
                f"{FLUX_SPACE_BASE}/gradio_api/call/infer",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as call_resp:
                if call_resp.status != 200:
                    return None
                call_data = await call_resp.json()
                event_id = call_data.get("event_id")
                if not event_id:
                    return None

            image_file_url = None
            async with session.get(
                f"{FLUX_SPACE_BASE}/gradio_api/call/infer/{event_id}",
                timeout=aiohttp.ClientTimeout(total=35),
            ) as sse_resp:
                if sse_resp.status != 200:
                    return None
                sse_text = await sse_resp.text()
                for line in sse_text.splitlines():
                    line = line.strip()
                    if line.startswith("data:"):
                        raw_json = line[5:].strip()
                        try:
                            parsed = json.loads(raw_json)
                            if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                                image_file_url = parsed[0].get("url")
                                if not image_file_url and parsed[0].get("path"):
                                    image_file_url = f"{FLUX_SPACE_BASE}/gradio_api/file={parsed[0]['path']}"
                                if image_file_url:
                                    break
                        except Exception:
                            continue

            if not image_file_url:
                return None

            async with session.get(
                image_file_url,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as img_resp:
                if img_resp.status == 200:
                    img_bytes = await img_resp.read()
                    if len(img_bytes) > 2000:
                        return img_bytes
    except Exception:
        return None
    return None


def _pollinations_url(prompt: str, model: Optional[str] = "flux") -> str:
    """Build a high-res image URL with prompt enhancement."""
    enhanced = prompt
    if not any(k in enhanced.lower() for k in ["photorealistic", "8k", "cinematic", "masterpiece", "detailed"]):
        enhanced = f"{prompt}, highly detailed, photorealistic, cinematic lighting, 8k resolution, sharp focus"
    # Keep URL concise to avoid URL length / gateway issues
    if len(enhanced) > 280:
        enhanced = enhanced[:280]
    encoded = urllib.parse.quote(enhanced)
    if model:
        return f"https://image.pollinations.ai/prompt/{encoded}?model={model}&nologo=true"
    return f"https://image.pollinations.ai/prompt/{encoded}?nologo=true"


_free_image_url = _pollinations_url


async def _fetch_pollinations_bytes(prompt: str) -> Optional[bytes]:
    """Fetch raw image bytes from Pollinations, respecting brief 402 FREE_LIMIT retry windows."""
    candidate_urls = [
        _pollinations_url(prompt, model="flux"),
        f"https://image.pollinations.ai/prompt/{urllib.parse.quote(prompt[:220])}?nologo=true",
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    async with aiohttp.ClientSession(headers=headers) as session:
        for raw_url in candidate_urls:
            for attempt in range(2):
                try:
                    async with session.get(raw_url, timeout=aiohttp.ClientTimeout(total=35)) as resp:
                        if resp.status == 200:
                            image_bytes = await resp.read()
                            if len(image_bytes) > 2000:
                                return image_bytes
                        elif resp.status == 402 and attempt == 0:
                            # Parse "Retry after Xs" from Pollinations FREE_LIMIT JSON
                            err_body = await resp.text()
                            m = re.search(r"Retry after\s+(\d+)s", err_body, re.IGNORECASE)
                            wait_s = int(m.group(1)) + 1 if m else 0
                            if 0 < wait_s <= 20:
                                await asyncio.sleep(wait_s)
                                continue
                            break
                        else:
                            break
                except Exception:
                    break
    return None


async def generate_branded_image_asset(
    prompt: str,
    gemini_api_key: str = "",
    hf_token: str = "",
) -> Optional[Tuple[str, str]]:
    """
    Multi-engine image generation pipeline returning (public_image_url, data_uri):
      1. Google Gemini Image (if configured & has quota)
      2. HuggingFace Inference FLUX.1-schnell (if HF_TOKEN set)
      3. FLUX.1-schnell Gradio Space (fast 1024x1024, zero provider watermark, no key)
      4. Pollinations FLUX/default (with 48px bottom logo crop + smart 402 handling)
    Every generated image receives the official LEARN.GPT watermark badge and is saved locally.
    """
    # 1. Gemini Image
    if gemini_api_key:
        data_uri, _ = await _generate_gemini_image(prompt, gemini_api_key)
        if data_uri and "," in data_uri:
            try:
                raw_bytes = base64.b64decode(data_uri.split(",", 1)[1])
                return _brand_and_persist_image(raw_bytes, crop_provider_bottom=False)
            except Exception:
                pass

    # 2. HuggingFace Inference API (with token)
    if hf_token:
        data_uri = await _generate_hf_image(prompt, hf_token)
        if data_uri and "," in data_uri:
            try:
                raw_bytes = base64.b64decode(data_uri.split(",", 1)[1])
                return _brand_and_persist_image(raw_bytes, crop_provider_bottom=False)
            except Exception:
                pass

    # 3. Public FLUX.1-schnell Gradio Space (1024x1024, zero watermark, ~5s)
    flux_bytes = await _generate_flux_space_bytes(prompt)
    if flux_bytes:
        try:
            return _brand_and_persist_image(flux_bytes, crop_provider_bottom=False)
        except Exception:
            pass

    # 4. Pollinations fallback (crops bottom 48px to eliminate third-party watermark)
    poll_bytes = await _fetch_pollinations_bytes(prompt)
    if poll_bytes:
        try:
            return _brand_and_persist_image(poll_bytes, crop_provider_bottom=True)
        except Exception:
            pass

    return None


async def _generate_branded_image(prompt: str) -> Optional[str]:
    """Backwards-compatible helper returning base64 data URI."""
    res = await generate_branded_image_asset(
        prompt,
        gemini_api_key=settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY", ""),
        hf_token=getattr(settings, "HF_TOKEN", "") or os.getenv("HF_TOKEN", ""),
    )
    return res[1] if res else None


generate_branded_image = _generate_branded_image


# ---------------------------------------------------------------------------
# Gemini Message Format Converter
# ---------------------------------------------------------------------------

def _to_gemini_contents(messages: List[Dict[str, Any]]) -> Tuple[str, List[Dict]]:
    """
    Convert OpenAI-style messages → (system_instruction, gemini_contents).
    Roles: 'assistant' → 'model'. System messages extracted as instruction.
    """
    system_instruction = ""
    contents = []

    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system":
            if isinstance(content, str):
                system_instruction = content
            continue

        gemini_role = "model" if role == "assistant" else "user"

        if isinstance(content, str):
            if content.strip():
                contents.append({"role": gemini_role, "parts": [{"text": content}]})
        elif isinstance(content, list):
            # Multimodal content list (text + image_url parts)
            parts = []
            for part in content:
                if part.get("type") == "text":
                    parts.append({"text": part.get("text", "")})
                elif part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    if url.startswith("data:"):
                        # Parse data URI
                        header, b64data = url.split(",", 1)
                        mime = header.split(":")[1].split(";")[0]
                        image_bytes = base64.b64decode(b64data)
                        parts.append({
                            "inline_data": {"mime_type": mime, "data": image_bytes}
                        })
            if parts:
                contents.append({"role": gemini_role, "parts": parts})

    return system_instruction, contents


# ---------------------------------------------------------------------------
# Main Intelligent Router
# ---------------------------------------------------------------------------

class IntelligentRouter:
    """
    Single entry point for all LLM operations.
    Automatically routes to the right model/mode based on intent.
    """

    def __init__(self):
        self.gemini_api_key = settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY", "")
        self.groq_api_key = settings.GROQ_API_KEY or os.getenv("GROQ_API_KEY", "")
        self.hf_token = getattr(settings, "HF_TOKEN", "") or os.getenv("HF_TOKEN", "")

        # Gemini client (lazy-init per request to avoid startup errors)
        self._gemini_client = None

        # Groq fallback client
        self.groq_client = AsyncGroq(api_key=self.groq_api_key) if self.groq_api_key else None

        # Circuit breaker — tracks Gemini 429 windows
        self.circuit_breaker = QuotaCircuitBreaker()

    def _get_gemini_client(self):
        if self._gemini_client is None and self.gemini_api_key:
            from google import genai
            self._gemini_client = genai.Client(api_key=self.gemini_api_key)
        return self._gemini_client

    def is_configured(self) -> bool:
        return bool(self.gemini_api_key or self.groq_api_key)

    # ------------------------------------------------------------------
    # Public API — same signature as old HostedLLMService
    # ------------------------------------------------------------------

    async def stream_chat_completion(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 2048,
        image_data: Optional[str] = None,   # base64 data URI from frontend
    ) -> AsyncGenerator[str, None]:
        """
        Yields text chunks (SSE deltas) for the entire response.
        Routes automatically based on intent; never needs manual model selection.
        """
        has_image = bool(image_data)
        intent = _detect_intent(messages, has_image_data=has_image)

        # ---- Manual override: user explicitly picked image-gen model ----
        if model == "flux-image-gen":
            intent = "IMAGE_GEN"

        # ---- Route ----
        if intent == "IMAGE_GEN":
            async for chunk in self._handle_image_gen(messages):
                yield chunk

        elif intent == "OCR_VISION":
            async for chunk in self._handle_vision(messages, image_data):
                yield chunk

        else:  # TEXT & Interactive Visual Diagrams (Mermaid.js)
            async for chunk in self._handle_text(messages, temperature, max_tokens, preferred_model=model):
                yield chunk

    # ------------------------------------------------------------------
    # TEXT — Automatic multi-model failover (Gemini → Groq chain)
    # ------------------------------------------------------------------

    async def _handle_text(
        self,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        preferred_model: Optional[str] = None
    ) -> AsyncGenerator[str, None]:
        # Filter empty messages to prevent API errors
        clean_messages = [
            m for m in messages if (isinstance(m.get("content"), str) and m.get("content").strip()) or isinstance(m.get("content"), list)
        ]
        if not clean_messages:
            clean_messages = messages

        # Route to HuggingFace Inference API for Qwen2.5-1.5B
        if preferred_model in ["qwen2.5-1.5b", "Qwen/Qwen2.5-1.5B-Instruct"]:
            async for chunk in self._stream_hf_text(clean_messages, temperature, max_tokens):
                yield chunk
            return

        # If user explicitly picked a Gemini model from the picker
        if preferred_model and preferred_model in GEMINI_TEXT_MODELS:
            yielded_gemini = False
            if self.circuit_breaker.gemini_available() and self.gemini_api_key:
                async for chunk in self._stream_gemini_text(clean_messages, temperature, max_tokens, preferred_model=preferred_model):
                    yield chunk
                    yielded_gemini = True
            if not yielded_gemini:
                async for chunk in self._stream_groq_text(clean_messages, temperature, max_tokens):
                    yield chunk
            return

        # 1. AUTO MODE & GROQ: Ultra-fast Groq LPU primary (sub-second TTFT, 1-2s completion)
        yielded_groq = False
        if self.groq_client:
            async for chunk in self._stream_groq_text(clean_messages, temperature, max_tokens, preferred_model=preferred_model):
                yield chunk
                yielded_groq = True

        # 2. Seamless fallback to Gemini if Groq is unavailable or exhausted
        if not yielded_groq and self.circuit_breaker.gemini_available() and self.gemini_api_key:
            async for chunk in self._stream_gemini_text(clean_messages, temperature, max_tokens):
                yield chunk

    async def _stream_hf_text(
        self,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
    ) -> AsyncGenerator[str, None]:
        """Stream text from HuggingFace Inference API — Qwen/Qwen2.5-1.5B-Instruct."""
        HF_CHAT_URL = "https://api-inference.huggingface.co/models/Qwen/Qwen2.5-1.5B-Instruct/v1/chat/completions"
        if not self.hf_token:
            import logging
            logging.info("HF_TOKEN not set; routing Qwen request directly to Groq fallback")
            async for chunk in self._stream_groq_text(messages, temperature, max_tokens, preferred_model="qwen/qwen3.8-27b"):
                yield chunk
            return

        headers = {
            "Authorization": f"Bearer {self.hf_token}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": "Qwen/Qwen2.5-1.5B-Instruct",
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }

        yielded_any = False
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    HF_CHAT_URL,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if resp.status != 200:
                        import logging
                        logging.warning(f"HuggingFace API returned {resp.status}; falling back to Groq")
                        async for chunk in self._stream_groq_text(messages, temperature, max_tokens, preferred_model="qwen/qwen3.8-27b"):
                            yield chunk
                        return

                    # Parse Server-Sent Events from HF streaming response
                    async for raw_line in resp.content:
                        line = raw_line.decode("utf-8", errors="ignore").strip()
                        if not line or line == "data: [DONE]":
                            continue
                        if line.startswith("data: "):
                            json_part = line[6:]
                            try:
                                data = json.loads(json_part)
                                delta = data.get("choices", [{}])[0].get("delta", {})
                                content = delta.get("content", "")
                                if content:
                                    yield content
                                    yielded_any = True
                            except (json.JSONDecodeError, IndexError, KeyError):
                                continue
        except asyncio.TimeoutError:
            import logging
            logging.warning("HuggingFace Qwen model timed out; falling back to Groq")
            if not yielded_any:
                async for chunk in self._stream_groq_text(messages, temperature, max_tokens, preferred_model="qwen/qwen3.8-27b"):
                    yield chunk
        except Exception as e:
            import logging
            logging.warning(f"HuggingFace error: {e}; falling back to Groq")
            if not yielded_any:
                async for chunk in self._stream_groq_text(messages, temperature, max_tokens, preferred_model="qwen/qwen3.8-27b"):
                    yield chunk

    async def _stream_gemini_text(
        self,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        preferred_model: Optional[str] = None
    ) -> AsyncGenerator[str, None]:
        try:
            from google import genai
            from google.genai import types

            client = self._get_gemini_client()
            if not client:
                return

            system_instruction, contents = _to_gemini_contents(messages)

            # Order models with preferred first if applicable
            candidate_models = list(GEMINI_TEXT_MODELS)
            if preferred_model and preferred_model in candidate_models:
                candidate_models.remove(preferred_model)
                candidate_models.insert(0, preferred_model)

            for model_name in candidate_models:
                try:
                    response = await asyncio.get_event_loop().run_in_executor(
                        None,
                        lambda m=model_name: client.models.generate_content_stream(
                            model=m,
                            contents=contents,
                            config=types.GenerateContentConfig(
                                system_instruction=system_instruction or None,
                                temperature=temperature,
                                max_output_tokens=max_tokens,
                            )
                        )
                    )

                    yielded_any = False
                    for chunk in response:
                        if chunk.text:
                            yield chunk.text
                            yielded_any = True
                    if yielded_any:
                        return  # Success!

                except Exception as model_err:
                    err_str = str(model_err)
                    if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                        retry_secs = _extract_retry_seconds(model_err)
                        self.circuit_breaker.report_429(retry_secs)
                    # Continue loop to try next Gemini model in the chain
                    continue

        except Exception:
            return  # Let caller failover to Groq

    async def _stream_groq_text(
        self,
        messages: List[Dict[str, Any]],
        temperature: float,
        max_tokens: int,
        preferred_model: Optional[str] = None
    ) -> AsyncGenerator[str, None]:
        if not self.groq_client:
            yield "⚠️ No Groq API key configured. Please add GROQ_API_KEY to .env as a fallback.\n"
            return

        # Prepare candidate models with preferred first
        candidate_models = list(GROQ_TEXT_MODELS)
        if preferred_model and preferred_model in candidate_models:
            candidate_models.remove(preferred_model)
            candidate_models.insert(0, preferred_model)
        elif preferred_model and (preferred_model.startswith(("openai/", "qwen/", "allam", "meta-llama/")) or "/" in preferred_model or "-7b" in preferred_model):
            candidate_models.insert(0, preferred_model)

        last_error = None
        for model_name in candidate_models:
            try:
                response = await self.groq_client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=True,
                )
                yielded_any = False
                async for chunk in response:
                    content = chunk.choices[0].delta.content
                    if content:
                        yield content
                        yielded_any = True
                if yielded_any:
                    return  # Success!
            except Exception as e:
                last_error = e
                continue  # Try next Groq model in failover chain

        if last_error:
            yield f"\n\n[All models temporarily exhausted]: {str(last_error)}\n"

    # ------------------------------------------------------------------
    # OCR / VISION — Gemini multimodal
    # ------------------------------------------------------------------

    async def _handle_vision(
        self,
        messages: List[Dict[str, Any]],
        image_data: Optional[str]
    ) -> AsyncGenerator[str, None]:
        try:
            from google import genai
            from google.genai import types

            client = self._get_gemini_client()
            if not client:
                # Fall back to Groq vision if available
                async for chunk in self._stream_groq_vision(messages):
                    yield chunk
                return

            # Extract the user's text prompt
            user_text = "Please read and analyze this image. Extract all text (OCR) and describe the visual content."
            for m in reversed(messages):
                if m.get("role") == "user":
                    content = m.get("content", "")
                    if isinstance(content, str) and content.strip():
                        user_text = content
                    break

            # Build multimodal parts
            parts = [{"text": user_text}]

            if image_data and image_data.startswith("data:"):
                header, b64data = image_data.split(",", 1)
                mime = header.split(":")[1].split(";")[0]
                image_bytes = base64.b64decode(b64data)
                parts.append({
                    "inline_data": {"mime_type": mime, "data": image_bytes}
                })

            # System instruction from messages
            system_instruction = ""
            for m in messages:
                if m.get("role") == "system":
                    system_instruction = m.get("content", "")
                    break

            response = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: client.models.generate_content_stream(
                    model="gemini-3.5-flash",
                    contents=[{"parts": parts}],
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction or None,
                        temperature=0.3,
                        max_output_tokens=2048,
                    )
                )
            )

            for chunk in response:
                if chunk.text:
                    yield chunk.text

        except Exception as e:
            err_str = str(e)
            if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                retry_secs = _extract_retry_seconds(e)
                self.circuit_breaker.report_429(retry_secs)
                yield "*[Gemini vision quota hit — trying Groq vision fallback]*\n\n"
                async for chunk in self._stream_groq_vision(messages):
                    yield chunk
            else:
                yield f"\n\n[Vision Error]: {err_str}\n"

    async def _stream_groq_vision(self, messages: List[Dict[str, Any]]) -> AsyncGenerator[str, None]:
        """Groq vision fallback using openai/gpt-oss-120b."""
        if not self.groq_client:
            yield "⚠️ No Groq API key configured for vision fallback.\n"
            return
        try:
            response = await self.groq_client.chat.completions.create(
                model="openai/gpt-oss-120b",
                messages=messages,
                temperature=0.3,
                max_tokens=2048,
                stream=True,
            )
            async for chunk in response:
                content = chunk.choices[0].delta.content
                if content:
                    yield content
        except Exception as e:
            yield f"\n\n[Groq Vision Error]: {str(e)}\n"

    # ------------------------------------------------------------------
    # IMAGE GENERATION — Qwen (Primary) → Gemini → HF FLUX → Free Engine
    # ------------------------------------------------------------------

    async def _qwen_enhance_prompt(self, prompt: str) -> str:
        """Uses Qwen/Groq to expand and enhance the image generation prompt with professional lighting and details."""
        try:
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are an expert visual prompt engineer for LEARN.GPT. "
                        "Given a user's image concept, return a refined, highly-detailed visual prompt covering composition, "
                        "cinematic lighting, realism, and style. Return ONLY the enhanced prompt string (under 45 words). "
                        "No quotes, no markdown, no preamble."
                    )
                },
                {"role": "user", "content": prompt}
            ]

            async def _collect() -> str:
                chunks = []
                async for ch in self._handle_text(messages, temperature=0.6, max_tokens=80):
                    chunks.append(ch)
                return "".join(chunks).strip().strip('"\'')

            enhanced = await asyncio.wait_for(_collect(), timeout=8.0)
            if len(enhanced) > 10 and not enhanced.startswith(("[All models", "⚠️")):
                return enhanced
            return prompt
        except Exception:
            return prompt

    async def _handle_image_gen(self, messages: List[Dict[str, Any]]) -> AsyncGenerator[str, None]:
        # Extract the prompt text
        raw_prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                content = m.get("content", "")
                if isinstance(content, str):
                    raw_prompt = content
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "text":
                            raw_prompt = part.get("text", "")
                break

        prompt = _extract_image_prompt(raw_prompt)
        if not prompt:
            prompt = "A futuristic AI laboratory with holographic interfaces, photorealistic, 8K"

        yield "🎨 **Generating high-resolution image with LEARN.GPT Visual AI...**\n\n"

        # Enhance prompt via Qwen/Groq (capped at 8s)
        enhanced_prompt = await self._qwen_enhance_prompt(prompt)

        # Multi-engine branded generation (Gemini -> HF Inference -> FLUX Space -> Pollinations)
        asset = await generate_branded_image_asset(
            enhanced_prompt,
            gemini_api_key=self.gemini_api_key,
            hf_token=self.hf_token,
        )
        if not asset and enhanced_prompt != prompt:
            asset = await generate_branded_image_asset(
                prompt,
                gemini_api_key=self.gemini_api_key,
                hf_token=self.hf_token,
            )

        if asset:
            image_path, _ = asset
            yield f"### 🖼️ *\"{prompt}\"*\n\n"
            yield f"![{prompt}]({image_path})\n\n"
            yield f"[📥 Download Full-Resolution Image]({image_path}?download=1)\n"
            return

        # Fallback to live backend image-proxy endpoint (supported at /api/v1/image-proxy)
        encoded_prompt = urllib.parse.quote(prompt)
        proxy_url = f"/api/v1/image-proxy?prompt={encoded_prompt}"
        yield f"### 🖼️ *\"{prompt}\"*\n\n"
        yield f"![{prompt}]({proxy_url})\n\n"
        yield f"[📥 Download Full-Resolution Image]({proxy_url}&download=1)\n"

    # ------------------------------------------------------------------
    # DIAGRAM — text explanation + inline diagram image
    # ------------------------------------------------------------------

    async def _handle_diagram(
        self,
        messages: List[Dict[str, Any]],
        temperature: float
    ) -> AsyncGenerator[str, None]:
        """Stream text explanation, then optionally append a diagram image."""

        # First stream the textual explanation
        async for chunk in self._handle_text(messages, temperature, 2048):
            yield chunk

        # Then attempt to generate a visual diagram
        raw_prompt = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                content = m.get("content", "")
                if isinstance(content, str):
                    raw_prompt = content
                break

        if raw_prompt:
            yield "\n\n---\n*📊 Generating LEARN.GPT visual architecture diagram...*\n\n"
            diagram_prompt = f"Clean technical diagram, flowchart, or architecture illustration of: {raw_prompt}. White background, labeled nodes, professional style."
            diag_asset = await generate_branded_image_asset(
                diagram_prompt,
                gemini_api_key=self.gemini_api_key,
                hf_token=self.hf_token,
            )
            if diag_asset:
                diag_path, _ = diag_asset
                yield f"![Diagram: {raw_prompt[:60]}]({diag_path})\n"
            else:
                encoded_diag = urllib.parse.quote(diagram_prompt)
                yield f"![Diagram: {raw_prompt[:60]}](/api/v1/image-proxy?prompt={encoded_diag})\n"


# ---------------------------------------------------------------------------
# Singleton instance — imported by chat.py as `hosted_llm`
# ---------------------------------------------------------------------------
hosted_llm = IntelligentRouter()
# Also export under new name for clarity
router = hosted_llm
