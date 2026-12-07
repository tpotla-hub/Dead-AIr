"""Settings loaded from the environment (.env in development)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv(override=True)  # .env wins over shell variables (e.g. a CLAUDE_EFFORT set by other tools)


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str | None
    public_url: str
    # Fast model for low voice latency; override with CLAUDE_MODEL.
    claude_model: str
    claude_effort: str
    claude_max_tokens: int
    # Sam's voice. ElevenLabs is Conversation Relay's default and recommended provider.
    # Audition voices in the Twilio Console (Voice > Settings > Text-to-speech).
    tts_provider: str
    sam_voice: str
    # Speech-to-text hints for story words the recognizer might miss.
    stt_hints: str

    @property
    def ws_url(self) -> str:
        """wss:// URL of the WebSocket endpoint, derived from PUBLIC_URL."""
        host = urlparse(self.public_url).netloc or self.public_url
        return f"wss://{host}/ws"


def load_settings() -> Settings:
    return Settings(
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY"),
        public_url=os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/"),
        claude_model=os.getenv("CLAUDE_MODEL", "claude-haiku-5-5"),
        claude_effort=os.getenv("CLAUDE_EFFORT", "low"),
        claude_max_tokens=int(os.getenv("CLAUDE_MAX_TOKENS", "4096")),  # room for adaptive thinking
        tts_provider=os.getenv("TTS_PROVIDER", "ElevenLabs"),
        sam_voice=os.getenv("SAM_VOICE", "UgBBYS2sOqTuMpoF3BR0"),
        stt_hints=os.getenv(
            "STT_HINTS",
            "Sam Keller,Rosie's Diner,Martha Greene,Dylan Price,Carla Ruiz,"
            "ninety one point four,eight thirty,Lakeside,Harlow Creek",
        ),
    )


settings = load_settings()
