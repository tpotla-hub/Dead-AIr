"""Act 1 game state and rules. The server owns the story; Claude only performs it.

Act 1 ("spot the pattern") is led by the caller. Sam reacts to whatever they say, and the server tracks:
  - which victims Sam has described (the caller may hear them in any order, or all at once),
  - the caller's "warmth": how close their best idea so far is to the answer (the radio),
  - how long they've been stuck, to time question-style hints and, last, the handover.
Act 1 ends when the caller names the radio (C1) or Sam hands it over. Then a scripted closing line plays
and the call ends.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum, IntEnum

from anthropic.types import MessageParam

MAX_ROOKIE = 2  # "rookie" at most twice per call
STUCK_TURNS_FOR_HINT = 1  # turns without progress (after all victims heard) before the next hint
MAX_CASE_TURNS = 10  # hard cap: Sam hands it over by this caller turn

VICTIMS: dict[str, str] = {"martha": "Martha Greene", "dylan": "Dylan Price", "carla": "Carla Ruiz"}

# Read by the server (in Sam's voice) when Sam asks to describe a victim, so the clue is always fair and short.
# Built from docs/STORY.md; decoys trimmed to the diner and the sister to keep Act 1 within 2-3 minutes.
VICTIM_LINES: dict[str, tuple[str, str]] = {  # (who, their evening)
    "martha": ("Martha Greene, sixty eight, retired teacher, the first one, thirteen days ago.",
               "Meatloaf at Rosie's Diner at six, called her sister at eight, then from about eight thirty she sat "
               "on the porch with her kitchen radio on. Dead at midnight."),
    "dylan": ("Dylan Price, twenty four, delivery driver, four days after Martha.",
              "Burger at Rosie's, last delivery at eight fifteen, then half an hour alone in his truck with the "
              "radio on. Dead at midnight."),
    "carla": ("Carla Ruiz, forty one, ER nurse, last night.",
              "Her night off: cooked at home, and around eight thirty a bath with the little radio on the shelf. "
              "At eight fifty two she texted a friend, quote, this song is so weird. Dead at midnight."),
}
_AGES = {"martha": "sixty eight", "dylan": "twenty four", "carla": "forty one"}

HINTS: dict[int, str] = {
    1: "What were they all doing between eight and nine?",
    2: "What would three strangers have in common at home at night? Something they were listening to?",
}

# Spoken by the server after Sam confirms the pattern; then the call ends (Act 2 will take over here).
CLOSING_LINE = "Next stop is the station. Let's find out who's on the air at eight thirty."


class Warmth(IntEnum):
    COLD = 0
    WARM = 1  # alone / at home in the evening
    WARMER = 2  # the same time, around eight thirty
    VERY_CLOSE = 3  # music, a song, something they listened to
    SOLVED = 4  # the radio, ninety one point four, the station, Carla's song


WARMTH_LABELS: dict[Warmth, str] = {
    Warmth.COLD: "cold: no real lead yet",
    Warmth.WARM: "warm: they were alone or at home in the evening",
    Warmth.WARMER: "warmer: something at the same time, around eight thirty",
    Warmth.VERY_CLOSE: "very close: music, a song, something they were listening to",
    Warmth.SOLVED: "solved: the radio",
}

# Keyword floor for each level. Claude's own judgement (in the <state> tag) can only raise it.
_LEVEL_PATTERNS: list[tuple[Warmth, re.Pattern[str]]] = [
    (Warmth.SOLVED, re.compile(
        r"\b(radios?|ninety[\s-]*one|91(\.4)?|fm|station|broadcast|dial|airwaves|the (same )?song)\b", re.I)),
    (Warmth.VERY_CLOSE, re.compile(r"\b(music|songs?|sing\w*|listen\w*|tunes?|hum\w*)\b", re.I)),
    (Warmth.WARMER, re.compile(
        r"\b(eight[\s-]*thirty|8[:.\s]?30|half past eight|same time|around eight|between eight|"
        r"what time|that time)\b", re.I)),
    (Warmth.WARM, re.compile(r"\b(alone|by themselves|at home|home alone|evening routine)\b", re.I)),
]
_ASKS_FOR_ALL = re.compile(r"\b(all (of )?them|all three|the (others|rest)|everyone|every victim)\b", re.I)
# A victim counts as described when their radio moment is spoken within one sentence
# (normally by the server reading VICTIM_LINES; sometimes Sam recites it anyway).
_TOLD_PATTERNS: dict[str, re.Pattern[str]] = {
    "martha": re.compile(r"\bporch\b[^.?!]*\bradio\b|\bradio\b[^.?!]*\bporch\b", re.I),
    "dylan": re.compile(r"\btruck\b[^.?!]*\bradio\b|\bradio\b[^.?!]*\btruck\b", re.I),
    "carla": re.compile(r"\b(bath|shelf)\b[^.?!]*\bradio\b|\bradio\b[^.?!]*\b(bath|shelf)\b", re.I),
}
_ROOKIE_RE = re.compile(r"\brookie\b", re.IGNORECASE)


class Stage(str, Enum):
    INTRO = "intro"  # the greeting asked the caller's name
    CASE = "case"  # the caller works the case
    OVER = "over"  # C1 found; closing line, then the call ends


class SpottedBy(str, Enum):
    CALLER = "caller"
    HANDOVER = "handover"


@dataclass
class CallState:
    call_sid: str
    act: int = 1
    stage: Stage = Stage.INTRO
    caller_name: str | None = None
    victims_told: set[str] = field(default_factory=set)
    warmth: Warmth = Warmth.COLD
    case_turns: int = 0
    stuck: int = 0  # turns without progress since all victims were heard (or since the last hint)
    turns_since_victim: int = 0  # case turns in a row with no new victim read (while some are untold)
    hint_stage: int = 0  # hints given so far (0, 1, 2)
    rookie_count: int = 0
    spotted_by: SpottedBy | None = None
    clues: set[str] = field(default_factory=set)
    history: list[MessageParam] = field(default_factory=list)
    cut_off_after: str | None = None  # what Sam had said when the caller cut in

    @property
    def act_over(self) -> bool:
        return self.stage is Stage.OVER

    @property
    def all_victims_told(self) -> bool:
        return self.victims_told >= VICTIMS.keys()


@dataclass
class TurnPlan:
    director_note: str
    final: bool = False  # this reply confirms C1 and ends the act
    handover: bool = False  # Sam gives the answer away
    hint: int | None = None  # hint number Sam was told to give, if the caller makes no progress
    can_solve: bool = False  # the caller had heard all three victims before this turn
    max_words: int = 25  # word budget for Sam's own words; the server cuts at a sentence end past 1.2x
    scripted: list[str] = field(default_factory=list)  # fixed lines the server speaks instead of calling Claude
    force_next_victim: bool = False  # read the next untold victim after Sam's reply even if Sam didn't ask


def keyword_warmth(text: str) -> Warmth:
    for level, pattern in _LEVEL_PATTERNS:
        if pattern.search(text):
            return level
    return Warmth.COLD


# Scripted end of Act 1 (server-owned, so it's always said right). CLOSING_LINE follows, then the call ends.
CONFIRM_LINE = ("I checked Martha's kitchen dial, Dylan's dashboard and Carla's shelf radio. "
                "All three were tuned to ninety one point four FM.")
HANDOVER_LINE = "All right, here it is. All three had a radio on around eight thirty. Write that down."


def credit_line(name: str | None) -> str:
    return f"That's it{', ' + name if name else ''}. The radio. Good eye."


def needs_solve_check(state: CallState, caller_text: str) -> bool:
    """True when the caller's line might name the pattern; then a quick Claude check decides (`solved`)."""
    return state.stage is Stage.CASE and state.all_victims_told and keyword_warmth(caller_text) is Warmth.SOLVED


def plan_turn(state: CallState, caller_text: str, solved: bool = False) -> TurnPlan:
    """Plan Sam's reply to this caller turn. `solved` comes from the server's check (see needs_solve_check)."""
    plan = TurnPlan(director_note="")
    lines: list[str] = []

    if state.stage is Stage.INTRO:
        lines.append(
            "The caller is replying to your greeting. If they gave a name, greet them by it once; if not, don't ask "
            "again. If they asked or said something else, respond to that first in one sentence. Then present "
            "Martha (lead-in such as \"Here's the first one.\", and \"describe\": [\"martha\"]), unless they "
            "asked to hear all three, then describe all three."
        )
    else:
        state.case_turns += 1
        heard = keyword_warmth(caller_text)
        # The radio only counts as the pattern once the caller has heard all three victims.
        plan.can_solve = state.all_victims_told
        if solved and plan.can_solve:
            plan.final = True
            plan.scripted = [credit_line(state.caller_name), CONFIRM_LINE]
        elif (state.hint_stage >= 2 and state.stuck >= STUCK_TURNS_FOR_HINT) or state.case_turns >= MAX_CASE_TURNS:
            plan.final = plan.handover = True
            plan.scripted = [HANDOVER_LINE, CONFIRM_LINE]
        else:
            best = max(state.warmth, min(heard, Warmth.VERY_CLOSE))
            lines.append(f"The caller's best idea so far is {WARMTH_LABELS[best]}. Build on it; never just say \"wrong\".")
            untold = [VICTIMS[k] for k in VICTIMS if k not in state.victims_told]
            if untold:
                if heard is Warmth.SOLVED:
                    lines.append(
                        "The caller noticed a radio, but they haven't heard every victim yet, so it isn't a pattern "
                        "yet. Credit the instinct in a few words (\"Hold on to that radio.\"), don't confirm "
                        "anything, and describe the next victim so they can check it against the others."
                    )
                lines.append(
                    f"Victims the caller hasn't heard yet: {', '.join(untold)}. The game reads a victim's evening for "
                    "you right after your reply: to present one, end your reply with a lead-in of a few words such as "
                    "\"Here's Dylan.\" (no age, job or date: the game's line has those) and list them in \"describe\". If the caller asked for all of them, list "
                    "all. If they're in the middle of a theory, engage with it and describe nobody this turn. "
                    "Otherwise respond in one short sentence and describe the next one. Don't linger."
                )
                if state.turns_since_victim >= 1:
                    plan.force_next_victim = True
                    lines.append("Respond in one short sentence, then lead in to the next victim; the game reads them now.")
                else:
                    lines.append("Keep it moving: unless the caller is mid-theory, present the next victim this turn.")
                if len(untold) == 1:
                    lines.append("The game ends Carla's line by asking what all three have in common; don't ask it yourself.")
            elif state.stuck >= STUCK_TURNS_FOR_HINT and state.hint_stage < 2:
                plan.hint = 1 if state.hint_stage == 0 and best < Warmth.WARMER else 2
                lines.append(
                    "If the caller's line shows real progress, build on that instead. Otherwise, after responding "
                    f"to what they said, ask this as a question, in your own words: \"{HINTS[plan.hint]}\""
                )
            else:
                lines.append("All three victims have been described. Help the caller narrow it down with a question.")

    lines.append(f"Word limit for your own words this reply: {plan.max_words} (the game's victim lines don't count).")
    if state.caller_name:
        lines.append(f"The caller's name is {state.caller_name}. Use it now and then, not in every line.")
    if state.rookie_count >= MAX_ROOKIE:
        lines.append("Do not say \"rookie\" again this call.")
    else:
        lines.append(f"You may say \"rookie\" at most {MAX_ROOKIE - state.rookie_count} more time(s) this call; "
                     "most lines shouldn't have it.")
    if state.cut_off_after is not None:
        said = state.cut_off_after.strip() or "nothing yet"
        lines.append(f"The caller just cut you off. You had only said: \"{said}\".")
    plan.director_note = "\n".join(lines)
    return plan


def recited_victims(text: str) -> set[str]:
    return {k for k, pattern in _TOLD_PATTERNS.items() if pattern.search(text)}


def victims_to_describe(state: CallState, report: TurnReport, sam_said: str, force_next: bool = False) -> list[str]:
    """Victim lines the server reads after Sam's reply, in story order, skipping any already heard.

    Read when Sam listed them in "describe", or when Sam's last sentence names an untold victim as a lead-in
    ("Here's Dylan.", "I'll read you Carla's evening."), since the tag is sometimes missing or incomplete.
    Skipped if Sam already recited that victim's radio moment this turn.
    """
    wanted = {k for k in report.describe if k in VICTIMS}
    sentences = [x for x in re.split(r"(?<=[.?!])\s+", sam_said.strip()) if x]
    last = sentences[-1].lower() if sentences else ""
    wanted |= {k for k in VICTIMS if k in last}
    already = state.victims_told | recited_victims(sam_said)
    if (state.stage is Stage.INTRO or force_next) and not (wanted - already):
        wanted |= {next(k for k in VICTIMS if k not in already)} if already < VICTIMS.keys() else set()
    return [k for k in VICTIMS if k in wanted and k not in already]


def victim_line(key: str, is_last: bool, sam_said: str = "") -> str:
    """The fixed line for a victim. Skips the who-part if Sam's lead-in already gave their name and age."""
    who, evening = VICTIM_LINES[key]
    already_introduced = _AGES[key] in sam_said.lower()
    line = evening if already_introduced else f"{who} {evening}"
    return line + (" So what do all three have in common?" if is_last else "")


@dataclass
class TurnReport:
    """What Claude reported in the <state> tag (None/empty when the tag was missing)."""
    present: bool = False
    level: int | None = None
    describe: list[str] = field(default_factory=list)
    name: str | None = None


def apply_turn_result(state: CallState, plan: TurnPlan, caller_text: str, spoken: str, report: TurnReport) -> None:
    """Update state after Sam's reply (also called when the reply was cut off)."""
    state.rookie_count += len(_ROOKIE_RE.findall(spoken))
    if report.name and not state.caller_name:
        state.caller_name = report.name.strip()[:40]
    before = len(state.victims_told)
    state.victims_told |= recited_victims(spoken)
    if state.stage is Stage.CASE and not state.all_victims_told:
        state.turns_since_victim = 0 if len(state.victims_told) > before else state.turns_since_victim + 1

    if state.stage is Stage.INTRO:
        state.stage = Stage.CASE
        return
    if state.stage is not Stage.CASE:
        return

    # Only the server's solve check ends the act; until then warmth tops out at "very close".
    reported = Warmth(max(0, min(3, report.level))) if report.level is not None else Warmth.COLD
    new = min(max(state.warmth, keyword_warmth(caller_text), reported), Warmth.VERY_CLOSE)
    progress = new > state.warmth
    state.warmth = new
    if progress:
        state.stuck = 0
    elif plan.hint is not None:
        state.hint_stage = plan.hint
        state.stuck = 0
    elif state.all_victims_told:
        state.stuck += 1

    if plan.final:
        state.warmth = Warmth.SOLVED
        state.spotted_by = SpottedBy.HANDOVER if plan.handover else SpottedBy.CALLER
        state.clues.add("C1")
        state.stage = Stage.OVER
