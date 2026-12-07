"""One call's conversation logic, shared by the WebSocket server and the terminal test mode."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import aclosing

from app.brain import SamBrain, TurnResult
import random

from app.game import (
    CLOSING_LINES, EMPTY_REPLY_LINES, GREETINGS, NEXT_VICTIM_LEADINS, VICTIMS, CallState, apply_turn_result,
    keep_sentence, needs_leadin, needs_solve_check, plan_turn, split_sentences, victim_line, victims_to_describe,
)

log = logging.getLogger(__name__)

CUT_OFF_PLACEHOLDER = "(Sam started to answer, but the caller cut in.)"


class CallSession:
    def __init__(self, call_sid: str, brain: SamBrain, greeting: str | None = None) -> None:
        self.state = CallState(call_sid=call_sid, greeting=greeting or random.choice(GREETINGS))
        self._brain = brain
        self.closing_line = random.choice(CLOSING_LINES)

    @property
    def act_over(self) -> bool:
        """True once Act 1 is done: play `closing_line` (not interruptible), then end the call."""
        return self.state.act_over

    async def reply(self, caller_text: str) -> AsyncIterator[str]:
        """Stream Sam's reply to one caller turn. Safe to cancel mid-stream (interruptions).

        Consume it inside `contextlib.aclosing(...)` so cancellation closes the stream and records history at once.
        """
        state = self.state
        if state.act_over:
            return
        solved = False
        if needs_solve_check(state, caller_text):
            last_sam = state.history[-1]["content"] if state.history else ""
            solved = await self._brain.judge_solved(caller_text, str(last_sam))
        plan = plan_turn(state, caller_text, solved)
        state.cut_off_after = None
        state.history.append({"role": "user", "content": caller_text})

        result = TurnResult()
        spoken = ""  # what the caller actually hears this turn (after the filter, plus server lines)
        try:
            if plan.scripted:  # end of the act: fixed lines, no improvising
                for line in plan.scripted:
                    piece = (" " if spoken else "") + line
                    spoken += piece
                    yield piece
                result.completed = True
                return

            # Sam's words go out sentence by sentence through the spoiler filter (see game.keep_sentence).
            pending = ""
            async with aclosing(self._brain.stream_reply(
                state.history, plan.director_note, result, plan.max_words, greeting=state.greeting
            )) as tokens:
                async for token in tokens:
                    pending += token
                    sentences, pending = split_sentences(pending)
                    for sentence in sentences:
                        if keep_sentence(state, plan, sentence):
                            piece = (" " if spoken else "") + sentence.strip()
                            spoken += piece
                            yield piece
                        else:
                            log.info("Filtered: %r", sentence.strip())
            if pending.strip() and keep_sentence(state, plan, pending):
                piece = (" " if spoken else "") + pending.strip()
                spoken += piece
                yield piece

            # The server reads the victims' evenings itself (fixed lines), right after Sam's lead-in.
            if not state.act_over:
                force = plan.force_next_victim or not spoken.strip()
                keys = victims_to_describe(state, result.report, result.spoken, force)  # raw text: lead-ins
                if not keys and not spoken.strip():
                    spoken = random.choice(EMPTY_REPLY_LINES)
                    yield spoken
                heard = len(state.victims_told)
                for i, key in enumerate(keys):
                    line = " " + victim_line(key, is_last=heard + i + 1 == len(VICTIMS), sam_said=spoken)
                    if i == 0 and needs_leadin(spoken, key):
                        line = " " + random.choice(NEXT_VICTIM_LEADINS) + line
                    spoken += line
                    yield line
        finally:
            # Runs on normal completion and on cancellation, so history always alternates user/assistant.
            state.history.append({"role": "assistant", "content": spoken.strip() or CUT_OFF_PLACEHOLDER})
            apply_turn_result(state, plan, caller_text, spoken, result.report)
            log.info(
                "call=%s stage=%s told=%s warmth=%s stuck=%d hints=%d name=%s rookie=%d by=%s completed=%s",
                state.call_sid, state.stage.value, sorted(state.victims_told), state.warmth.name, state.stuck,
                state.hint_stage, state.caller_name, state.rookie_count, state.spotted_by, result.completed,
            )

    def interrupted(self, spoken: str) -> None:
        """The caller talked over Sam. Keep only what Sam actually said, so Claude knows where it was cut off."""
        state = self.state
        state.cut_off_after = spoken
        if state.history and state.history[-1]["role"] == "assistant":
            state.history[-1] = {
                "role": "assistant",
                "content": (spoken.strip() + " —") if spoken.strip() else CUT_OFF_PLACEHOLDER,
            }
