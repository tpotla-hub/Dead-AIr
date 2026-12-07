"""Terminal test mode: type as the caller, read Sam's replies. Same logic as the phone path.

Run:  python -m app.cli
- Press Ctrl+C while Sam is talking to interrupt (what was printed counts as spoken).
- Type /state to see the game state, /quit (or Ctrl+D) to hang up.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

from app.brain import SamBrain
from app.config import settings
from app.session import CallSession


async def _speak(session: CallSession, caller_text: str, printed: list[str]) -> None:
    async with contextlib.aclosing(session.reply(caller_text)) as tokens:
        async for token in tokens:
            printed.append(token)
            print(token, end="", flush=True)


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    if not settings.anthropic_api_key:
        print("Note: ANTHROPIC_API_KEY is not set; the SDK will try other credentials (e.g. `ant auth login`).")
    session = CallSession("CLI-TEST", SamBrain(settings))
    loop = asyncio.get_running_loop()

    print(f"[model: {settings.claude_model}, effort: {settings.claude_effort}]\n")
    print(f"SAM: {session.state.greeting}\n")
    while True:
        try:
            caller_text = (await asyncio.to_thread(input, "YOU: ")).strip()
        except EOFError:
            break
        if not caller_text:
            continue
        if caller_text == "/quit":
            break
        if caller_text == "/state":
            s = session.state
            print(f"  act={s.act} stage={s.stage.value} told={sorted(s.victims_told)} warmth={s.warmth.name} "
                  f"case_turns={s.case_turns} stuck={s.stuck} hints={s.hint_stage} name={s.caller_name} "
                  f"rookie={s.rookie_count} clues={sorted(s.clues)}\n")
            continue

        printed: list[str] = []
        print("SAM: ", end="", flush=True)
        task = asyncio.create_task(_speak(session, caller_text, printed))
        loop.add_signal_handler(signal.SIGINT, task.cancel)
        try:
            await task
        except asyncio.CancelledError:
            print(" [interrupted]", end="")
            session.interrupted("".join(printed))
        finally:
            loop.remove_signal_handler(signal.SIGINT)
        print("\n")
        if session.act_over:
            print(f"SAM: {session.closing_line}\n")
            print(f"[Act 1 complete: C1 found by {session.state.spotted_by.value}. On a phone call, the call ends here.]")
            return
    print("[call ended]")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
