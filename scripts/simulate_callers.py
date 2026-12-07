"""Playtest Act 1 with simulated naive callers (Claude plays a caller who doesn't know the story).

Run from the repo root:  python scripts/simulate_callers.py [--model MODEL] [--out PATH]
Each caller talks to the real Sam code path (CallSession) until Act 1 ends or MAX_TURNS.
Writes a markdown transcript and prints a summary. Costs a few cents in API calls.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import datetime as dt
import sys
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import anthropic  # noqa: E402

from app.brain import SamBrain  # noqa: E402
from app.config import settings  # noqa: E402
from app.session import CallSession  # noqa: E402

MAX_TURNS = 16
WORDS_PER_SECOND = 2.5  # rough speaking rate for both sides
TURN_OVERHEAD_SECONDS = 1.5  # end-of-speech detection + model latency per exchange

PERSONAS: dict[str, str] = {
    "curious": "Your name is Priya. You're curious and ask lots of questions about each victim before guessing. "
               "Friendly, chatty.",
    "confused": "Your name is Tom. You're easily confused: you mix up the victims' names and details, ask Sam to "
                "repeat things, and sometimes misunderstand what's going on.",
    "impatient": "Your name is Jess. You're impatient: short replies, you want to get to the point, you guess fast "
                 "and sometimes say things like 'just tell me' or 'come on'.",
    "theorist": "Your name is Marcus. You love big theories: poison, a serial killer, the diner, the sister, a "
                "cult. You throw out theories confidently before considering the details.",
    "quiet": "Your name is Lee. You're shy and say very little: 'uh', 'okay', 'not sure', 'hm'. You only offer an "
             "idea when Sam asks you something very direct, and even then it's short.",
}

CALLER_SYSTEM = """You are role-playing an ordinary person who has just phoned a voice mystery game. You know \
nothing about its story. You only know what the detective on the line (Sam) tells you.

Your persona: {persona}

Rules:
- Reply with only the words you'd say out loud on the phone: usually one short sentence, never more than two.
- No stage directions, no quotation marks, no narration.
- Think like a regular person hearing this for the first time, not like an expert puzzle solver. Don't jump to \
the answer unless the details you've heard really point you there.
- Never mention being an AI, a simulation or a game tester."""


@dataclass
class Transcript:
    persona: str
    lines: list[tuple[str, str]] = field(default_factory=list)  # (speaker, text)
    solved_by: str | None = None
    turns: int = 0

    @property
    def avg_sam_words(self) -> float:
        replies = [len(text.split()) for who, text in self.lines[1:] if who == "SAM"]
        return sum(replies) / len(replies) if replies else 0.0

    @property
    def sam_seconds(self) -> float:
        return sum(len(text.split()) for who, text in self.lines if who == "SAM") / WORDS_PER_SECOND

    @property
    def est_seconds(self) -> float:
        words = sum(len(text.split()) for _, text in self.lines)
        return words / WORDS_PER_SECOND + self.turns * TURN_OVERHEAD_SECONDS


async def caller_reply(client: anthropic.AsyncAnthropic, model: str, persona: str,
                       convo: list[anthropic.types.MessageParam]) -> str:
    msg = await client.messages.create(
        model=model,
        max_tokens=200,
        output_config={"effort": "low"},
        system=CALLER_SYSTEM.format(persona=persona),
        messages=convo,
    )
    text = "".join(b.text for b in msg.content if b.type == "text").strip() or "Hm."
    # Real callers say a sentence or two per turn; the model rambles, so keep the first two sentences.
    return " ".join(re.split(r"(?<=[.?!])\s+", text)[:2])


async def run_caller(name: str, persona: str, brain: SamBrain, client: anthropic.AsyncAnthropic,
                     model: str) -> Transcript:
    session = CallSession(f"SIM-{name}", brain)
    t = Transcript(persona=name)
    greeting = session.state.greeting
    t.lines.append(("SAM", greeting))
    convo: list[anthropic.types.MessageParam] = [{"role": "user", "content": greeting}]
    while t.turns < MAX_TURNS and not session.act_over:
        said = await caller_reply(client, model, persona, convo)
        convo.append({"role": "assistant", "content": said})
        t.lines.append(("CALLER", said))
        t.turns += 1
        async with aclosing(session.reply(said)) as tokens:
            sam = "".join([tok async for tok in tokens]).strip() or "..."
        s = session.state
        t.lines.append(("SAM", sam))
        t.lines.append(("STATE", f"warmth={s.warmth.name} told={sorted(s.victims_told)} stuck={s.stuck} "
                                  f"hints={s.hint_stage} rookie={s.rookie_count}"))
        if session.act_over:
            t.lines.append(("SAM", session.closing_line))
            t.solved_by = s.spotted_by.value if s.spotted_by else None
            break
        convo.append({"role": "user", "content": sam})
    return t


def render(transcripts: list[Transcript], model: str) -> str:
    out = [f"# Act 1 playtest: simulated naive callers ({dt.date.today().isoformat()})", "",
           f"Sam model: `{settings.claude_model}` (effort {settings.claude_effort}). Caller model: `{model}`. "
           f"Estimated time = words / {WORDS_PER_SECOND} per second + {TURN_OVERHEAD_SECONDS}s per exchange.", "",
           "| Caller | C1 | Found by | Caller turns | Avg Sam words | Sam talking | Est. total |", "|---|---|---|---|---|---|---|"]
    for t in transcripts:
        out.append(f"| {t.persona} | {'yes' if t.solved_by else 'NO'} | {t.solved_by or '-'} | {t.turns} | "
                   f"{t.avg_sam_words:.0f} | {t.sam_seconds / 60:.1f} min | {t.est_seconds / 60:.1f} min |")
    for t in transcripts:
        out += ["", f"## {t.persona}", ""]
        for speaker, text in t.lines:
            out.append(f"> _{text}_" if speaker == "STATE" else f"**{speaker}:** {text}")
            out.append("")
    return "\n".join(out)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="claude-haiku-5-5", help="model playing the callers")
    parser.add_argument("--out", default=str(ROOT / "docs" / "playtests" / f"act1-{dt.date.today()}.md"))
    parser.add_argument("--only", nargs="*", choices=list(PERSONAS), help="run only these personas")
    args = parser.parse_args()

    brain = SamBrain(settings)
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    names = args.only or list(PERSONAS)
    transcripts = await asyncio.gather(*(run_caller(n, PERSONAS[n], brain, client, args.model) for n in names))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(list(transcripts), args.model))
    for t in transcripts:
        print(f"{t.persona:10} C1={'yes' if t.solved_by else 'NO ':3} by={t.solved_by or '-':8} "
              f"turns={t.turns:2} avg_sam_words={t.avg_sam_words:3.0f} sam={t.sam_seconds / 60:.1f} min "
              f"total={t.est_seconds / 60:.1f} min")
    print(f"Transcript: {out}")


if __name__ == "__main__":
    asyncio.run(main())
