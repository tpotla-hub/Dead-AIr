"""Act 1 game state and rules. The server owns the story; Claude only performs it.

Act 1 ("spot the pattern") is led by the caller. Sam reacts to whatever they say, and the server tracks:
  - which victims Sam has described (the caller may hear them in any order, or all at once),
  - the caller's "warmth": how close their best idea so far is to the answer (the radio),
  - how long they've been stuck, to time question-style hints and, last, the handover.
Act 1 ends when the caller names the radio (C1) or Sam hands it over. Then a scripted closing line plays
and the call ends.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from enum import Enum, IntEnum

from anthropic.types import MessageParam

MAX_ROOKIE = 2  # "rookie" at most twice per call
STUCK_TURNS_FOR_HINT = 1  # turns without progress (after all victims heard) before the next hint
MAX_CASE_TURNS = 10  # hard cap: Sam hands it over by this caller turn

VICTIMS: dict[str, str] = {"martha": "Martha Greene", "dylan": "Dylan Price", "carla": "Carla Ruiz"}

# Fixed lines the server speaks in Sam's voice (server-owned, so the story is always told right).
# Written to sound like a tired, friendly cop talking, not a narrator. Each has variants, picked at random.

GREETINGS: tuple[str, ...] = (  # beat 1, spoken by Twilio as the welcome greeting: no case details yet
    "Hey, you must be the new detective. Sam Keller, Harlow Creek Homicide. Welcome aboard. "
    "Sorry it's not a quieter first day. What's your name?",
    "There you are. Sam Keller, Homicide. You're my new partner, right? Welcome to Harlow Creek PD. "
    "What do I call you?",
    "Hey, the new detective? Sam Keller. Welcome to Homicide, such as it is. Fair warning, it's not gonna "
    "be a slow first day. What's your name?",
    "Sam Keller, Harlow Creek Homicide. You're the new one, huh? Honestly, glad you're here. What's your name?",
)

# Victim lines: (who, when, their evening). Built from docs/STORY.md; decoys trimmed to the diner and the sister.
# Each evening keeps the radio and its place (porch / truck / bath, shelf) in one sentence: see _TOLD_PATTERNS.
# The server skips the who or when part if Sam's own lead-in already said it.
VICTIM_LINES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "martha": (
        ("Martha Greene, sixty eight, retired teacher.", "She was the first, thirteen days ago.",
         "Meatloaf at Rosie's Diner around six, called her sister at eight, and from about eight thirty she's "
         "out on the porch with her kitchen radio on. Dead at midnight."),
        ("First one's Martha Greene. Sixty eight, retired teacher.", "Thirteen days ago.",
         "She has meatloaf at Rosie's Diner at six, calls her sister at eight, then sits on the porch from about "
         "eight thirty with her kitchen radio playing. Midnight, she's gone."),
    ),
    "dylan": (
        ("Dylan Price, twenty four, delivery driver.", "Four days after Martha.",
         "Grabs a burger at Rosie's, finishes his last delivery at eight fifteen, then sits alone in his truck "
         "for half an hour with the radio on. Dead at midnight."),
        ("Then there's Dylan Price. Twenty four, drove deliveries.", "That's four days after Martha.",
         "Burger at Rosie's, last drop-off at eight fifteen, then half an hour sitting alone in his truck with "
         "the radio going. Dead at midnight, same as her."),
    ),
    "carla": (
        ("Carla Ruiz, forty one, ER nurse.", "That was last night.",
         "Her night off. She cooks at home, and around eight thirty she's in the bath with the little radio on "
         "the shelf. At eight fifty two she texts a friend, and I'm quoting, this song is so weird. "
         "Dead at midnight."),
        ("And then Carla Ruiz. Forty one, ER nurse.", "Last night.",
         "It's her night off. Cooks at home, then around eight thirty takes a bath with the little radio going "
         "on the shelf. Eight fifty two, she texts a friend: this song is so weird. Midnight, gone."),
    ),
}
_WHEN_MARKERS = {"martha": "thirteen days", "dylan": "four days after", "carla": "last night"}
_AGES = {"martha": "sixty eight", "dylan": "twenty four", "carla": "forty one"}
COMMON_THREAD_QUESTIONS = ("So. What do these three have in common?", "Okay. Three people. What's the thread?")
NEXT_VICTIM_LEADINS = ("Here's the next one.", "Okay, next one.")
EMPTY_REPLY_LINES = ("Okay. Walk me through what you're seeing.", "Hm. Keep going, what else jumps out?")

# Spoiler filter for Sam's own words before C1 (see keep_sentence).
_SPOILER_RE = re.compile(
    r"\b(radios?|songs?|music\w*|stations?|broadcast\w*|fm|dial|frequenc\w*|airwaves|tuned?|"
    r"ninety[\s-]*one|91(\.4)?|listen\w*)\b", re.I)
_LISTEN_RE = re.compile(r"\blisten\w*\b", re.I)
_SENTENCE_SPLIT = re.compile(r"(?<=[.?!])[\"')]?\s+")

HINTS: dict[int, str] = {
    1: "What were they all doing between eight and nine?",
    2: "What would three strangers have in common at home at night? Something they were listening to?",
}

# Spoken after Sam's confirmation; then the call ends (Act 2 will take over here).
CLOSING_LINES = (
    "So, next stop's the station. Let's find out who's on the air at eight thirty.",
    "Alright. We call that station next. I wanna know who's on the air at eight thirty.",
)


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
    greeting: str = GREETINGS[0]  # the welcome greeting Twilio spoke (beat 1)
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


# Scripted end of Act 1 (server-owned, so it's always said right). A closing line follows, then the call ends.
CONFIRM_LINES = (
    "I already checked. Martha's kitchen dial, Dylan's dashboard, Carla's shelf radio. All three on ninety one "
    "point four FM.",
    "And look, I checked the radios. Martha's kitchen dial, Dylan's dashboard, Carla's shelf radio. Every one of "
    "them tuned to ninety one point four FM.",
)
HANDOVER_LINES = (
    "Okay, I'll just say it. All three had a radio on around eight thirty. Write that down.",
    "Look, here's what's been bugging me. All three of them had a radio going around eight thirty.",
)


def credit_line(name: str | None) -> str:
    who = f", {name}" if name else ""
    return random.choice((f"That's it{who}. The radio. Nice work.", f"Yeah. Yeah, that's it{who}. The radio."))


def needs_solve_check(state: CallState, caller_text: str) -> bool:
    """True when the caller's line might name the pattern; then a quick Claude check decides (`solved`)."""
    return state.stage is Stage.CASE and state.all_victims_told and keyword_warmth(caller_text) is Warmth.SOLVED


def plan_turn(state: CallState, caller_text: str, solved: bool = False) -> TurnPlan:
    """Plan Sam's reply to this caller turn. `solved` comes from the server's check (see needs_solve_check)."""
    plan = TurnPlan(director_note="")
    lines: list[str] = []

    if state.stage is Stage.INTRO:
        plan.max_words = 55
        lines.append(
            "Beat 2 of the opening. The caller is answering your greeting, probably with their name. Greet them by "
            "name like a person would, with a touch of small talk (if they asked how you are or said nice to meet "
            "you, answer that in a few words). If they didn't give a name, don't ask again. Then ease into the "
            "case in your own words: you need fresh eyes; three murders in two weeks; different people, different "
            "nights, but every one of them died at exactly midnight. End with a short lead-in to the first victim "
            "(for example \"Let me walk you through them.\") and put \"martha\" in \"describe\". "
            "Example of the feel: \"Good to meet you, Alex. Grab a coffee, because I need fresh eyes on something. "
            "Three murders in two weeks. Different people, different nights, but every one of them died at exactly "
            "midnight. Let me walk you through them.\" That's only the feel: use your own words (don't reuse "
            "\"grab a coffee\" or \"fresh eyes\" every call) and the caller's real name, never Alex."
        )
    else:
        state.case_turns += 1
        heard = keyword_warmth(caller_text)
        # The radio only counts as the pattern once the caller has heard all three victims.
        plan.can_solve = state.all_victims_told
        if solved and plan.can_solve:
            plan.final = True
            plan.scripted = [credit_line(state.caller_name), random.choice(CONFIRM_LINES)]
        elif (state.hint_stage >= 2 and state.stuck >= STUCK_TURNS_FOR_HINT) or state.case_turns >= MAX_CASE_TURNS:
            plan.final = plan.handover = True
            plan.scripted = [random.choice(HANDOVER_LINES), random.choice(CONFIRM_LINES)]
        else:
            best = max(state.warmth, min(heard, Warmth.VERY_CLOSE))
            lines.append(f"The caller's best idea so far is {WARMTH_LABELS[best]}. Build on it; never just say \"wrong\".")
            untold = [VICTIMS[k] for k in VICTIMS if k not in state.victims_told]
            if untold:
                if heard is Warmth.SOLVED:
                    lines.append(
                        "The caller noticed a radio, but they haven't heard every victim yet, so it isn't a pattern "
                        "yet. Credit the instinct in a few words of your own (vary it; not always \"hold on to that\"), don't confirm "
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


def split_sentences(text: str) -> tuple[list[str], str]:
    """Split streamed text into complete sentences and the unfinished rest."""
    parts = _SENTENCE_SPLIT.split(text)
    return [p for p in parts[:-1] if p.strip()], parts[-1]


def keep_sentence(state: CallState, plan: TurnPlan, sentence: str) -> bool:
    """Server-side spoiler filter for Sam's own words, before the caller has solved Act 1.

    Drops a sentence that mentions the radio, music, a song, the station or similar (only hint 2 may say
    "listening"), or that names a victim the caller hasn't heard described yet. Victim lines read by the
    server don't pass through here.
    """
    if state.act_over:
        return True
    for match in _SPOILER_RE.finditer(sentence):
        if not (plan.hint == 2 and _LISTEN_RE.fullmatch(match.group(0))):
            return False
    lowered = sentence.lower()
    for key, full in VICTIMS.items():
        if key not in state.victims_told and re.search(rf"\b{full.split()[0].lower()}\b", lowered):
            return False
    return True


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
    """A fixed line for a victim, skipping the who/when parts Sam's own lead-in already covered."""
    who, when, evening = random.choice(VICTIM_LINES[key])
    said = sam_said.lower()
    parts = [p for p, covered in ((who, _AGES[key] in said), (when, _WHEN_MARKERS[key] in said)) if not covered]
    line = " ".join([*parts, evening])
    return line + (" " + random.choice(COMMON_THREAD_QUESTIONS) if is_last else "")


def needs_leadin(sam_said: str, key: str) -> bool:
    """True if Sam's reply doesn't already lead in to this victim."""
    said = sam_said.lower()
    if _AGES[key] in said or VICTIMS[key].split()[0].lower() in " ".join(said.split()[-25:]):
        return False
    tail = " ".join(said.split()[-10:])
    return not any(p in tail for p in ("here's", "next one", "first one", "walk you", "let me"))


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
