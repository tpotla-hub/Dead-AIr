"""Claude as Sam's brain: one streamed call per turn returns the spoken reply plus a <state> tag."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import anthropic
from anthropic.types import MessageParam

from app.config import Settings
from app.game import TurnReport

log = logging.getLogger(__name__)

PROMPTS = Path(__file__).parent / "prompts"
_ACT1_TEMPLATE = (PROMPTS / "sam_act1.md").read_text()

FALLBACK_LINE = "Line's crackling, rookie. Say that again?"
_STATE_RE = re.compile(r"<state>(.*?)</state>", re.DOTALL)
_UNSPEAKABLE = str.maketrans("", "", "*_#`")
_SENTENCE_END = re.compile(r"[.?!][\"')]?(?=\s|$)")


def system_prompt(director_note: str, greeting: str) -> str:
    return _ACT1_TEMPLATE.format(greeting=greeting, director_note=director_note)


def parse_state_tag(tag: dict[str, object]) -> TurnReport:
    level = tag.get("level")
    describe = tag.get("describe")
    name = tag.get("name")
    return TurnReport(
        present=True,
        level=int(level) if isinstance(level, (int, float)) else None,
        describe=[str(t).lower() for t in describe] if isinstance(describe, list) else [],
        name=name.strip() if isinstance(name, str) and name.strip() else None,
    )


@dataclass
class TurnResult:
    spoken: str = ""  # everything streamed to the caller
    report: TurnReport = field(default_factory=TurnReport)  # from the <state> tag
    completed: bool = False  # False if the stream was cancelled or failed


_JUDGE_SYSTEM = """You judge one line in a phone mystery game. Three victims each had a radio on around \
eight thirty in the evening before they died. Decide whether the caller's latest line puts forward the radio \
(or a radio station, a broadcast, or the same song on the radio) as what all three victims had in common.
- Yes: they name it as the link, as a statement or a question ("they all had the radio on", "same station?"), \
even if they also mention other guesses.
- No: they only mention one victim's radio, say the radio isn't it, or are just repeating a detail without \
proposing it as the common thread.
Answer with exactly one word: yes or no."""


class SamBrain:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def judge_solved(self, caller_text: str, sam_before: str) -> bool:
        """Quick yes/no check: does the caller name the radio as the common thread? Used only on candidate turns."""
        try:
            msg = await self._client.messages.create(
                model=self._settings.claude_model,
                max_tokens=1024,
                output_config={"effort": "low"},
                system=_JUDGE_SYSTEM,
                messages=[{"role": "user", "content": f"Sam just said: {sam_before}\nCaller: {caller_text}"}],
            )
        except anthropic.APIError:
            log.exception("Solve check failed; treating as not solved")
            return False
        answer = "".join(b.text for b in msg.content if b.type == "text").strip().lower()
        log.info("Solve check: %r -> %s", caller_text, answer)
        return answer.startswith("yes")

    async def stream_reply(
        self, history: list[MessageParam], director_note: str, result: TurnResult, max_words: int | None = None,
        *, greeting: str,
    ) -> AsyncIterator[str]:
        """Yield speakable text tokens. Fills `result` as it goes, so a cancelled caller still sees what was said.

        Everything from the first "<" or the first line break after some speech is held back: that's the
        <state> tag (or the model's notes), never spoken.
        If `max_words` is set, the reply is cut at the first sentence end past about 1.2x that many words
        (the tag is then lost and the game falls back to its own checks).
        """
        hard_limit = int(max_words * 1.2) if max_words else None
        tail = ""  # text after the first "<"
        holding = False
        try:
            async with self._client.messages.stream(
                model=self._settings.claude_model,
                max_tokens=self._settings.claude_max_tokens,
                output_config={"effort": self._settings.claude_effort},
                system=system_prompt(director_note, greeting),
                messages=history,
            ) as stream:
                async for text in stream.text_stream:
                    if holding:
                        tail += text
                        continue
                    if "<" in text:
                        speak, _, rest = text.partition("<")
                        holding, tail = True, "<" + rest
                        text = speak
                    if "\n" in text and (result.spoken + text.split("\n")[0]).strip():
                        # Sam speaks in one paragraph; anything after a line break is notes or the tag, never spoken.
                        speak, _, rest = text.partition("\n")
                        holding, tail = True, rest + tail
                        text = speak
                    text = text.translate(_UNSPEAKABLE)
                    cut = False
                    if hard_limit and not holding and len((result.spoken + text).split()) >= hard_limit:
                        end = _SENTENCE_END.search(text)
                        if end:  # stop at the first sentence end in this chunk
                            text, cut = text[: end.end()].rstrip(), True
                    if text:
                        result.spoken += text
                        yield text
                    if cut:
                        log.info("Reply cut at %d words (limit %d)", len(result.spoken.split()), max_words)
                        result.completed = True
                        return
                final = await stream.get_final_message()
            if final.stop_reason == "refusal":
                log.warning("Claude refused a turn: %s", getattr(final, "stop_details", None))
                if not result.spoken.strip():
                    result.spoken = FALLBACK_LINE
                    yield FALLBACK_LINE
        except anthropic.APIError:
            log.exception("Claude API error")
            if not result.spoken.strip():
                result.spoken = FALLBACK_LINE
                yield FALLBACK_LINE
            return

        result.completed = True
        if not result.spoken.strip():
            log.warning("Empty reply (stop_reason=%s); tail was %r", final.stop_reason, tail[:200])
            result.spoken = FALLBACK_LINE
            yield FALLBACK_LINE
        match = _STATE_RE.search(tail)
        if match:
            try:
                result.report = parse_state_tag(json.loads(match.group(1)))
            except (json.JSONDecodeError, AttributeError, TypeError, ValueError):
                log.warning("Unparseable state tag: %r", match.group(1))
        else:
            log.warning("Reply had no state tag")
