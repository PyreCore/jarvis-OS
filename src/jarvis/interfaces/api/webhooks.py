# Copyright (C) 2026 Barthélemy Houot
# This file is part of jarvis-OS, licensed under the GNU AGPL-3.0-or-later.
# See the LICENSE file or <https://www.gnu.org/licenses/agpl-3.0.html>.

"""Endpoints webhook pour déclencher des automatisations depuis l'extérieur.

Expose :
  - POST /api/webhooks/trigger     → déclenche une routine par nom
  - POST /api/webhooks/event       → envoie un événement brut au proactive engine
  - POST /api/webhooks/chat        → envoie un message au LLM et retourne la réponse

Authentification : signature HMAC-SHA256 dans le header X-Webhook-Signature.
Si WEBHOOK_SECRET n'est pas configuré, les webhooks sont ouverts (dev mode).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time

from fastapi import APIRouter, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, Field

router = APIRouter()

_WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "")
_WEBHOOK_TIMESTAMP_TOLERANCE: int = 300  # 5 min


# ── Modèles ───────────────────────────────────────────────────────────────────


class TriggerBody(BaseModel):
    """Corps de la requête pour déclencher une routine."""

    routine: str = Field(..., description="Nom de la routine à déclencher")
    payload: dict | None = Field(default=None, description="Données supplémentaires")


class EventBody(BaseModel):
    """Corps de la requête pour envoyer un événement brut."""

    type: str = Field(..., description="Type d'événement (ex: weather_alert, calendar_conflict)")
    data: dict = Field(default_factory=dict, description="Données de l'événement")
    source: str = Field(default="webhook", description="Source de l'événement")


class ChatBody(BaseModel):
    """Corps de la requête pour envoyer un message au LLM."""

    message: str = Field(..., min_length=1, description="Message à envoyer au LLM")
    session_id: str | None = Field(default=None, description="ID de session (optionnel)")
    context: dict | None = Field(default=None, description="Contexte supplémentaire")


# ── Helpers ───────────────────────────────────────────────────────────────────


def _verify_signature(payload: bytes, signature: str) -> bool:
    """Vérifie la signature HMAC-SHA256 d'un webhook."""
    if not _WEBHOOK_SECRET:
        return True  # Pas de secret configuré = mode ouvert (dev)
    expected = hmac.new(
        _WEBHOOK_SECRET.encode(), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def _check_timestamp(timestamp_header: str | None) -> bool:
    """Vérifie que le timestamp n'est pas trop ancien (anti-replay)."""
    if not timestamp_header or not _WEBHOOK_SECRET:
        return True
    try:
        ts = int(timestamp_header)
        return abs(time.time() - ts) < _WEBHOOK_TIMESTAMP_TOLERANCE
    except (ValueError, TypeError):
        return False


# ── Routes ────────────────────────────────────────────────────────────────────


@router.post("/api/webhooks/trigger")
async def webhook_trigger(request: Request, body: TriggerBody) -> dict:
    """Déclenche une routine existante par son nom.

    Le webhook cherche la routine dans le RoutineStore, la déclenche
    via fire_routine(), et retourne le résultat.
    """
    # Vérification signature
    raw_body = await request.body()
    sig = request.headers.get("X-Webhook-Signature", "")
    ts = request.headers.get("X-Webhook-Timestamp", "")
    if not _verify_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Signature invalide")
    if not _check_timestamp(ts):
        raise HTTPException(status_code=403, detail="Timestamp expiré")

    store = getattr(request.app.state, "routine_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Routines désactivées")

    routine = store.get_routine(body.routine)
    if routine is None:
        raise HTTPException(status_code=404, detail=f"Routine '{body.routine}' introuvable")

    from jarvis.engine.background.routines import fire_routine

    proactive = getattr(request.app.state, "proactive_queue", None)
    broadcast = proactive.broadcast_event if proactive else lambda e: None

    run = await fire_routine(routine, store, broadcast)
    if run is None:
        return {"status": "skipped", "reason": "Run actif existant"}

    return {
        "status": run.status.value,
        "run_id": run.id,
        "routine": body.routine,
    }


@router.post("/api/webhooks/event")
async def webhook_event(request: Request, body: EventBody) -> dict:
    """Reçoit un événement brut externe et l'injecte dans le proactive engine.

    Utilisable pour : alertes météo, notifications Home Assistant,
    événements calendrier, signaux GitHub, etc.
    """
    raw_body = await request.body()
    sig = request.headers.get("X-Webhook-Signature", "")
    ts = request.headers.get("X-Webhook-Timestamp", "")
    if not _verify_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Signature invalide")
    if not _check_timestamp(ts):
        raise HTTPException(status_code=403, detail="Timestamp expiré")

    proactive = getattr(request.app.state, "proactive_queue", None)
    if proactive is None:
        raise HTTPException(status_code=503, detail="Proactive engine indisponible")

    event = {
        "type": body.type,
        "data": body.data,
        "source": body.source,
    }
    proactive.broadcast_event(event)

    logger.info("Webhook event reçu", type=body.type, source=body.source)
    return {"status": "dispatched", "type": body.type}


@router.post("/api/webhooks/chat")
async def webhook_chat(request: Request, body: ChatBody) -> dict:
    """Envoie un message au LLM via le Gateway et retourne la réponse.

    Permet d'intégrer jarvis-OS dans des pipelines externes
    (n8n, Zapier, scripts CI, etc.).
    """
    raw_body = await request.body()
    sig = request.headers.get("X-Webhook-Signature", "")
    ts = request.headers.get("X-Webhook-Timestamp", "")
    if not _verify_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Signature invalide")
    if not _check_timestamp(ts):
        raise HTTPException(status_code=403, detail="Timestamp expiré")

    gateway = getattr(request.app.state, "gateway", None)
    if gateway is None:
        raise HTTPException(status_code=503, detail="Gateway indisponible")

    session, _route, response = await gateway.handle(
        body.message,
        session_id=body.session_id,
        stream=False,
    )

    return {
        "response": str(response),
        "session_id": str(session.id),
    }


@router.post("/api/webhooks/register")
async def webhook_register_routine(request: Request, body: dict) -> dict:
    """Enregistre une nouvelle routine webhook dans le RoutineStore.

    Body attendu :
      - name : nom unique de la routine
      - action_prompt : instruction à exécuter
      - target_channel : canal de sortie (défaut: notification)
    """
    raw_body = await request.body()
    sig = request.headers.get("X-Webhook-Signature", "")
    ts = request.headers.get("X-Webhook-Timestamp", "")
    if not _verify_signature(raw_body, sig):
        raise HTTPException(status_code=403, detail="Signature invalide")
    if not _check_timestamp(ts):
        raise HTTPException(status_code=403, detail="Timestamp expiré")

    store = getattr(request.app.state, "routine_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Routines désactivées")

    from jarvis.engine.background.routines import Routine, TriggerType

    name = body.get("name", "").strip()
    action_prompt = body.get("action_prompt", "").strip()
    if not name or not action_prompt:
        raise HTTPException(status_code=400, detail="name et action_prompt requis")

    routine = Routine(
        name=name,
        trigger=TriggerType.WEBHOOK,
        action_prompt=action_prompt,
        target_channel=body.get("target_channel", "notification"),
    )
    store.register(routine)

    logger.info("Routine webhook enregistrée", name=name)
    return {"status": "registered", "name": name}
