"""FastAPI app: Twilio webhook (/voice) and Conversation Relay WebSocket (/ws)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from xml.sax.saxutils import quoteattr

from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect

import random

from app.brain import SamBrain
from app.config import settings
from app.game import GREETINGS
from app.session import CallSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dead_air")

app = FastAPI(title="Dead Air")
brain = SamBrain(settings)
sessions: dict[str, CallSession] = {}  # in memory, keyed by Twilio CallSid

# Twilio doesn't document a "speech finished" message, or whether `end` waits for queued speech,
# so we wait roughly as long as the remaining speech takes before ending the call.
WORDS_PER_SECOND = 2.4
END_MARGIN_SECONDS = 1.5


def speech_seconds(text: str) -> float:
    return len(text.split()) / WORDS_PER_SECOND + END_MARGIN_SECONDS


@app.get("/")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/voice")
async def voice() -> Response:
    """Twilio calls this when someone dials our number. The TwiML hands the call to Conversation Relay.

    A random greeting variant is spoken by Twilio; its index goes back to us in the `setup` message
    (`customParameters`, from the <Parameter> element) so Sam knows how the call opened.
    """
    greeting_index = random.randrange(len(GREETINGS))
    twiml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response><Connect>"
        f"<ConversationRelay url={quoteattr(settings.ws_url)}"
        f" welcomeGreeting={quoteattr(GREETINGS[greeting_index])}"
        ' welcomeGreetingInterruptible="any" interruptible="any"'
        f" ttsProvider={quoteattr(settings.tts_provider)}"
        f" voice={quoteattr(settings.sam_voice)}"
        f" hints={quoteattr(settings.stt_hints)}"
        ' language="en-US">'
        f'<Parameter name="greeting" value="{greeting_index}" />'
        "</ConversationRelay>"
        "</Connect></Response>"
    )
    return Response(content=twiml, media_type="text/xml")


@app.websocket("/ws")
async def relay(ws: WebSocket) -> None:
    await ws.accept()
    session: CallSession | None = None
    speaking: asyncio.Task[None] | None = None
    pending_prompt = ""  # pieces of an utterance until Twilio marks it last

    async def stop_speaking() -> None:
        nonlocal speaking
        if speaking and not speaking.done():
            speaking.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await speaking
        speaking = None

    async def end_act(sess: CallSession, still_queued: str) -> None:
        """Play Sam's closing line (not interruptible), wait for it to be spoken, then end the call."""
        await ws.send_json({"type": "text", "token": sess.closing_line, "last": True, "interruptible": False})
        await asyncio.sleep(speech_seconds(still_queued + " " + sess.closing_line))
        log.info("Act 1 over; ending call %s", sess.state.call_sid)
        await ws.send_json({"type": "end", "handoffData": json.dumps({"reason": "act1_complete"})})

    async def speak(sess: CallSession, caller_text: str) -> None:
        said = ""
        async with contextlib.aclosing(sess.reply(caller_text)) as tokens:
            async for token in tokens:
                said += token
                await ws.send_json({"type": "text", "token": token, "last": False})
        await ws.send_json({"type": "text", "token": "", "last": True})
        if sess.act_over:
            await end_act(sess, still_queued=said)

    try:
        while True:
            msg = json.loads(await ws.receive_text())
            kind = msg.get("type")

            if kind == "setup":
                call_sid = msg.get("callSid", "unknown")
                params = msg.get("customParameters") or {}
                try:
                    greeting = GREETINGS[int(params.get("greeting", 0))]
                except (ValueError, IndexError):
                    greeting = GREETINGS[0]
                session = sessions.setdefault(call_sid, CallSession(call_sid, brain, greeting))
                log.info("Call %s connected from %s", call_sid, msg.get("from"))

            elif kind == "prompt" and session is not None and not session.act_over:
                pending_prompt += msg.get("voicePrompt", "")
                if not msg.get("last", True):
                    continue
                caller_text, pending_prompt = pending_prompt.strip(), ""
                if not caller_text:
                    continue
                log.info("Caller: %s", caller_text)
                await stop_speaking()
                speaking = asyncio.create_task(speak(session, caller_text))

            elif kind == "interrupt" and session is not None:
                spoken = msg.get("utteranceUntilInterrupt", "")
                log.info("Interrupted after: %r", spoken)
                if session.act_over:
                    continue  # the closing line is under way; let the call end
                await stop_speaking()
                session.interrupted(spoken)
                if session.act_over:  # the caller cut off Sam's confirmation: still close the act
                    speaking = asyncio.create_task(end_act(session, still_queued=""))

            elif kind == "error":
                log.error("Conversation Relay error: %s", msg.get("description"))

            else:
                log.debug("Ignored message: %s", msg)

    except WebSocketDisconnect:
        log.info("WebSocket closed")
    finally:
        await stop_speaking()
        if session is not None:
            sessions.pop(session.state.call_sid, None)
