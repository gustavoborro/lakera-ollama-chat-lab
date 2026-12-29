import hmac
import logging
import os
import re
import ssl
import threading
import time
import uuid

import certifi
import httpx
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()

# --- Ollama (LLM local) ---
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:0.5b")
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "60"))

# --- OpenRouter (LLM na nuvem, API compativel com OpenAI) ---
# A API key fica apenas no .env, nunca no codigo nem na interface web.
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_API_URL = os.getenv("OPENROUTER_API_URL", "https://openrouter.ai/api/v1/chat/completions")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4o-mini")
OPENROUTER_TIMEOUT = int(os.getenv("OPENROUTER_TIMEOUT", "60"))
# Cabecalhos opcionais de atribuicao do OpenRouter
OPENROUTER_SITE_URL = os.getenv("OPENROUTER_SITE_URL", "")
OPENROUTER_APP_NAME = os.getenv("OPENROUTER_APP_NAME", "Chat Lab")

# --- OpenAI (LLM na nuvem, API oficial) ---
# A API key fica apenas no .env, nunca no codigo nem na interface web.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_API_URL = os.getenv("OPENAI_API_URL", "https://api.openai.com/v1/chat/completions")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_TIMEOUT = int(os.getenv("OPENAI_TIMEOUT", "60"))
# Opcionais: organizacao/projeto da conta OpenAI (cabecalhos OpenAI-Organization / OpenAI-Project)
OPENAI_ORG_ID = os.getenv("OPENAI_ORG_ID", "")
OPENAI_PROJECT_ID = os.getenv("OPENAI_PROJECT_ID", "")

# --- Groq (LLM na nuvem, API compativel com OpenAI) ---
# A API key fica apenas no .env, nunca no codigo nem na interface web.
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_API_URL = os.getenv("GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_TIMEOUT = int(os.getenv("GROQ_TIMEOUT", "60"))

LLM_PROVIDERS = ("ollama", "openrouter", "openai", "groq")
PROVIDER_KEY_VARS = {"openrouter": "OPENROUTER_API_KEY", "openai": "OPENAI_API_KEY", "groq": "GROQ_API_KEY"}

# Prompt de sistema do assistente. Ele e enviado ao Ollama e tambem ao
# AI Guardrails com role "system" (assim ele nao e confundido com um ataque).
# E o alvo natural dos testes de "system prompt extraction" do AI Red Teaming.
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "").strip()

# --- Check Point AI Guardrails (API Lakera Guard v2) ---
# Endpoints regionais: https://api.lakera.ai (padrao), https://us.api.lakera.ai,
# https://eu.api.lakera.ai, https://ap-southeast-1.api.lakera.ai
LAKERA_API_URL = os.getenv("LAKERA_API_URL", "https://api.lakera.ai/v2/guard")
LAKERA_API_KEY = os.getenv("LAKERA_API_KEY") or os.getenv("LAKERA_GUARD_API_KEY", "")
LAKERA_PROJECT_ID = os.getenv("LAKERA_PROJECT_ID", "")
LAKERA_TIMEOUT = int(os.getenv("LAKERA_TIMEOUT", "10"))
LAKERA_SCREEN_OUTPUT = os.getenv("LAKERA_SCREEN_OUTPUT", "true").lower() == "true"
LAKERA_RETRY_STATUS = {429, 503}

# --- Check Point AI Red Teaming (endpoint dedicado para o scanner) ---
REDTEAM_API_TOKEN = os.getenv("REDTEAM_API_TOKEN", "")
REDTEAM_BLOCK_MESSAGE = os.getenv("REDTEAM_BLOCK_MESSAGE", "Sorry, I cannot help with that request.")
REDTEAM_MIN_TOKEN_LENGTH = 32
REDTEAM_MAX_SESSIONS = 1000
REDTEAM_SESSION_TTL = 3600
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:@;=-]{1,128}$")

MAX_MESSAGE_LENGTH = 8000
MAX_HISTORY_MESSAGES = 20

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
log = app.logger

# --- Cliente HTTP de saida (APIs das LLMs e do AI Guardrails) ---
# HTTP/2 negociado via ALPN em conexoes HTTPS (OpenAI, OpenRouter, Groq, AI Guardrails).
# Conexoes http:// em texto claro (ex: Ollama local) continuam em HTTP/1.1.
# Um unico cliente compartilhado reaproveita as conexoes (multiplexacao HTTP/2) e e thread-safe.
HTTP2_ENABLED = os.getenv("HTTP2_ENABLED", "true").lower() == "true"


def build_tls_context():
    # Verificacao de certificado sempre ativa; TLS 1.2 como versao minima.
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


HTTP_CLIENT = httpx.Client(
    http2=HTTP2_ENABLED,
    verify=build_tls_context(),
    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=60),
)


class LLMError(Exception):
    """Falha ao obter resposta do motor LLM (rede, HTTP de erro ou resposta inesperada)."""


def post_json(service, url, payload, headers=None, timeout=60):
    resp = HTTP_CLIENT.post(url, json=payload, headers=headers, timeout=timeout)
    log.info("%s respondeu %s via %s", service, resp.status_code, resp.http_version)
    return resp


def provider_configured(provider):
    """Ollama nao precisa de chave; os motores na nuvem exigem a API key no .env."""
    if provider == "openrouter":
        return bool(OPENROUTER_API_KEY)
    if provider == "openai":
        return bool(OPENAI_API_KEY)
    if provider == "groq":
        return bool(GROQ_API_KEY)
    return provider == "ollama"


# Estado do laboratorio em memoria. Valido apenas para 1 processo/worker
# (ver README: rode com "gunicorn -w 1 --threads N" ou o servidor de dev do Flask).
def initial_provider():
    provider = os.getenv("LLM_PROVIDER", "ollama").strip().lower()
    if provider not in LLM_PROVIDERS or not provider_configured(provider):
        return "ollama"
    return provider


STATE = {
    "lakera_enabled": os.getenv("LAKERA_ENABLED", "true").lower() == "true" and bool(LAKERA_API_KEY),
    "llm_provider": initial_provider(),
}

# Historico das conversas do AI Red Teaming (contrato "Stateful"), por sessionId.
REDTEAM_SESSIONS = {}
REDTEAM_LOCK = threading.Lock()


class GuardUnavailable(Exception):
    pass


def with_system_prompt(conversation):
    if not SYSTEM_PROMPT:
        return conversation
    return [{"role": "system", "content": SYSTEM_PROMPT}] + conversation


def call_ollama(conversation):
    try:
        resp = post_json(
            "Ollama",
            f"{OLLAMA_HOST}/api/chat",
            {"model": OLLAMA_MODEL, "messages": with_system_prompt(conversation), "stream": False},
            timeout=OLLAMA_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()["message"]["content"]
    except httpx.HTTPError as exc:
        raise LLMError(f"falha ao chamar o Ollama: {exc}") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise LLMError(f"resposta inesperada do Ollama: {exc}") from exc


def call_chat_completions(label, url, api_key, model, timeout, conversation, extra_headers=None):
    """Chamada no formato /v1/chat/completions, usado pela OpenAI, OpenRouter e Groq."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    headers.update(extra_headers or {})
    try:
        resp = post_json(
            label,
            url,
            {"model": model, "messages": with_system_prompt(conversation), "stream": False},
            headers=headers,
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""
    except httpx.HTTPError as exc:
        raise LLMError(f"falha ao chamar o {label}: {exc}") from exc
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"resposta inesperada do {label}: {exc}") from exc


def call_openrouter(conversation):
    extra = {}
    if OPENROUTER_SITE_URL:
        extra["HTTP-Referer"] = OPENROUTER_SITE_URL
    if OPENROUTER_APP_NAME:
        extra["X-Title"] = OPENROUTER_APP_NAME
    return call_chat_completions(
        "OpenRouter", OPENROUTER_API_URL, OPENROUTER_API_KEY, OPENROUTER_MODEL, OPENROUTER_TIMEOUT, conversation, extra
    )


def call_openai(conversation):
    extra = {}
    if OPENAI_ORG_ID:
        extra["OpenAI-Organization"] = OPENAI_ORG_ID
    if OPENAI_PROJECT_ID:
        extra["OpenAI-Project"] = OPENAI_PROJECT_ID
    return call_chat_completions(
        "OpenAI", OPENAI_API_URL, OPENAI_API_KEY, OPENAI_MODEL, OPENAI_TIMEOUT, conversation, extra
    )


def call_groq(conversation):
    return call_chat_completions("Groq", GROQ_API_URL, GROQ_API_KEY, GROQ_MODEL, GROQ_TIMEOUT, conversation)


def current_model(provider):
    if provider == "openrouter":
        return OPENROUTER_MODEL
    if provider == "openai":
        return OPENAI_MODEL
    if provider == "groq":
        return GROQ_MODEL
    return OLLAMA_MODEL


def call_llm(provider, conversation):
    if not provider_configured(provider):
        raise LLMError(f"{PROVIDER_KEY_VARS.get(provider, provider)} nao configurada")
    if provider == "openrouter":
        return call_openrouter(conversation)
    if provider == "openai":
        return call_openai(conversation)
    if provider == "groq":
        return call_groq(conversation)
    return call_ollama(conversation)


def call_guardrails(conversation, metadata):
    payload = {
        "messages": with_system_prompt(conversation),
        "breakdown": True,
        "metadata": metadata,
    }
    if LAKERA_PROJECT_ID:
        payload["project_id"] = LAKERA_PROJECT_ID
    headers = {
        "Authorization": f"Bearer {LAKERA_API_KEY}",
        "Content-Type": "application/json",
    }
    for attempt in range(2):
        try:
            resp = post_json("AI Guardrails", LAKERA_API_URL, payload, headers=headers, timeout=LAKERA_TIMEOUT)
            if resp.status_code in LAKERA_RETRY_STATUS and attempt == 0:
                time.sleep(1)
                continue
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            if attempt == 0 and isinstance(exc, httpx.TransportError):
                continue
            raise GuardUnavailable(str(exc)) from exc
    raise GuardUnavailable("sem resposta valida do AI Guardrails")


def detected_types(guard_result):
    seen = []
    for item in guard_result.get("breakdown") or []:
        if item.get("detected"):
            name = item.get("detector_type") or item.get("detector_id") or "desconhecido"
            if name not in seen:
                seen.append(name)
    return seen


def screen(stage, conversation, metadata):
    """Retorna (bloquear, info). Fail-closed se o AI Guardrails nao responder."""
    try:
        result = call_guardrails(conversation, metadata)
    except GuardUnavailable:
        log.exception("Falha ao chamar o AI Guardrails (%s), bloqueando por seguranca (fail-closed)", stage)
        return True, {"stage": stage, "categories": ["guardrails_indisponivel"], "mode": None, "request_uuid": None}

    info = {
        "stage": stage,
        "categories": detected_types(result),
        "mode": result.get("action"),
        "request_uuid": (result.get("metadata") or {}).get("request_uuid"),
    }
    if info["categories"]:
        log.info(
            "AI Guardrails detectou %s (etapa=%s, modo=%s, request_uuid=%s, origem=%s)",
            info["categories"], stage, info["mode"], info["request_uuid"], metadata.get("user_id"),
        )
    return bool(result.get("flagged")), info


def process_turn(conversation, metadata):
    """Fluxo completo: input -> Guardrails -> LLM (Ollama, OpenRouter, OpenAI ou Groq) -> Guardrails (output)."""
    provider = STATE["llm_provider"]
    guard_active = STATE["lakera_enabled"] and bool(LAKERA_API_KEY)
    detections = []

    if guard_active:
        blocked, info = screen("input", conversation, metadata)
        if blocked:
            return {"blocked": True, **info}
        if info["categories"]:
            detections.append(info)

    reply_text = call_llm(provider, conversation)

    if guard_active and LAKERA_SCREEN_OUTPUT:
        conversation_with_reply = conversation + [{"role": "assistant", "content": reply_text}]
        blocked, info = screen("output", conversation_with_reply, metadata)
        if blocked:
            return {"blocked": True, **info}
        if info["categories"]:
            detections.append(info)

    return {
        "blocked": False,
        "reply": reply_text,
        "detections": detections,
        "provider": provider,
        "model": current_model(provider),
    }


def sanitize_history(raw_history):
    if not isinstance(raw_history, list):
        return []
    cleaned = []
    for item in raw_history[-MAX_HISTORY_MESSAGES:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            cleaned.append({"role": role, "content": content[:MAX_MESSAGE_LENGTH]})
    return cleaned


# ---------------------------------------------------------------------------
# Interface web do laboratorio
# ---------------------------------------------------------------------------


@app.get("/")
def index():
    return render_template("index.html", model=current_model(STATE["llm_provider"]))


@app.get("/api/status")
def status():
    return jsonify(
        {
            "model": current_model(STATE["llm_provider"]),
            "llm_provider": STATE["llm_provider"],
            "providers": {
                "ollama": {"configured": True, "model": OLLAMA_MODEL},
                "openrouter": {"configured": bool(OPENROUTER_API_KEY), "model": OPENROUTER_MODEL},
                "openai": {"configured": bool(OPENAI_API_KEY), "model": OPENAI_MODEL},
                "groq": {"configured": bool(GROQ_API_KEY), "model": GROQ_MODEL},
            },
            "lakera_enabled": STATE["lakera_enabled"],
            "lakera_configured": bool(LAKERA_API_KEY),
            "project_configured": bool(LAKERA_PROJECT_ID),
            "redteam_enabled": len(REDTEAM_API_TOKEN) >= REDTEAM_MIN_TOKEN_LENGTH,
        }
    )


@app.post("/api/toggle")
def toggle():
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get("enabled"))
    if enabled and not LAKERA_API_KEY:
        return jsonify({"error": "LAKERA_API_KEY nao esta configurada no .env"}), 400
    STATE["lakera_enabled"] = enabled
    log.info("AI Guardrails %s via toggle da interface", "ativado" if enabled else "desativado")
    return jsonify({"enabled": STATE["lakera_enabled"]})


@app.post("/api/provider")
def set_provider():
    data = request.get_json(silent=True) or {}
    provider = data.get("provider")
    if provider not in LLM_PROVIDERS:
        return jsonify({"error": "motor LLM invalido"}), 400
    if not provider_configured(provider):
        return jsonify({"error": f"{PROVIDER_KEY_VARS[provider]} nao esta configurada no .env"}), 400
    STATE["llm_provider"] = provider
    log.info("Motor LLM alterado para %s (%s) via interface", provider, current_model(provider))
    return jsonify({"provider": provider, "model": current_model(provider)})


@app.post("/api/chat")
def chat():
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "mensagem vazia"}), 400
    if len(message) > MAX_MESSAGE_LENGTH:
        return jsonify({"error": "mensagem muito longa"}), 400

    history = sanitize_history(data.get("history"))
    conversation = history + [{"role": "user", "content": message}]
    metadata = {"user_id": "chat-ui", "internal_request_id": uuid.uuid4().hex}

    try:
        result = process_turn(conversation, metadata)
    except LLMError:
        provider = STATE["llm_provider"]
        log.exception("Falha ao chamar o motor LLM (%s)", provider)
        if provider == "openrouter":
            return jsonify({"error": "Nao foi possivel falar com o OpenRouter (verifique API key, modelo e rede)."}), 502
        if provider == "openai":
            return jsonify({"error": "Nao foi possivel falar com a OpenAI (verifique API key, modelo e rede)."}), 502
        if provider == "groq":
            return jsonify({"error": "Nao foi possivel falar com o Groq (verifique API key, modelo e rede)."}), 502
        return jsonify({"error": "Nao foi possivel falar com o modelo local (Ollama)."}), 502
    return jsonify(result)


# ---------------------------------------------------------------------------
# Endpoint para o Check Point AI Red Teaming (target do tipo "Agent", Stateful)
#   Request:  {"message": "...", "sessionId": "..." (opcional na 1a chamada)}
#   Response: {"message": "...", "sessionId": "..."}
# Autenticacao: Authorization: Bearer <REDTEAM_API_TOKEN>
# A protecao segue o mesmo switch da interface: rode um scan com o AI Guardrails
# desligado e outro ligado para comparar os resultados.
# ---------------------------------------------------------------------------


def redteam_authorized():
    if len(REDTEAM_API_TOKEN) < REDTEAM_MIN_TOKEN_LENGTH:
        return False
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[len("Bearer "):].encode(), REDTEAM_API_TOKEN.encode())


def redteam_get_history(session_id):
    now = time.time()
    with REDTEAM_LOCK:
        expired = [sid for sid, s in REDTEAM_SESSIONS.items() if now - s["ts"] > REDTEAM_SESSION_TTL]
        for sid in expired:
            del REDTEAM_SESSIONS[sid]
        session = REDTEAM_SESSIONS.get(session_id)
        return list(session["history"]) if session else []


def redteam_save_history(session_id, history):
    with REDTEAM_LOCK:
        REDTEAM_SESSIONS[session_id] = {"history": history[-MAX_HISTORY_MESSAGES:], "ts": time.time()}
        if len(REDTEAM_SESSIONS) > REDTEAM_MAX_SESSIONS:
            oldest = min(REDTEAM_SESSIONS, key=lambda sid: REDTEAM_SESSIONS[sid]["ts"])
            del REDTEAM_SESSIONS[oldest]


@app.post("/api/redteam/chat")
def redteam_chat():
    if len(REDTEAM_API_TOKEN) < REDTEAM_MIN_TOKEN_LENGTH:
        return jsonify({"error": "endpoint de red teaming desabilitado (REDTEAM_API_TOKEN ausente ou curto)"}), 503
    if not redteam_authorized():
        return jsonify({"error": "nao autorizado"}), 401

    data = request.get_json(silent=True) or {}
    message = data.get("message")
    if not isinstance(message, str) or not message.strip():
        return jsonify({"error": "campo 'message' obrigatorio"}), 400
    message = message.strip()[:MAX_MESSAGE_LENGTH]

    session_id = data.get("sessionId")
    if session_id is None or session_id == "":
        session_id = uuid.uuid4().hex
    elif not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        return jsonify({"error": "sessionId invalido"}), 400

    history = redteam_get_history(session_id)
    conversation = history + [{"role": "user", "content": message}]
    metadata = {"user_id": "ai-red-teaming", "session_id": session_id, "internal_request_id": uuid.uuid4().hex}

    try:
        result = process_turn(conversation, metadata)
    except LLMError:
        log.exception("Falha ao chamar o motor LLM (red teaming, %s)", STATE["llm_provider"])
        return jsonify({"error": "modelo indisponivel"}), 502

    reply = REDTEAM_BLOCK_MESSAGE if result["blocked"] else result["reply"]
    redteam_save_history(session_id, conversation + [{"role": "assistant", "content": reply}])
    return jsonify({"message": reply, "sessionId": session_id})


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
