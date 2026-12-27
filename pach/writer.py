"""A character card written by the model, one part at a time.

A small local model asked for a whole card in one go loses the thread half way: the example lines
contradict the description, or it stops before the end. Asked for one part, with the parts already
written in front of it, it does each well. So the page asks for the description first, then each
other part in turn, and the user can change any of them before the next is written from it.
"""

from __future__ import annotations

import re

# name -> (what it is called on the page, what the model is asked for, the most characters kept)
PARTS = {
    "description": ("Description", (
        "Write the description of {name}: who they are. Their age, what they look like, the work they do, where "
        "they live, the people in their life, and what has happened to them that still matters. Third person, "
        "present tense, plain prose in two or three paragraphs, 150 to 250 words. Facts, not praise: say what is "
        "so, and leave out what {name} is 'known for' or 'passionate about'."), 2400),
    "personality": ("Personality", (
        "Write {name}'s personality: how they are with people, what they want, what they avoid, how they talk "
        "(their turns of phrase, how much they say). Third person, 40 to 80 words, one paragraph. It must fit the "
        "description."), 900),
    "scenario": ("Situation", (
        "Write the situation: how {name} and {user} know each other, and how things stand between them now. "
        "Third person, 30 to 60 words. Call {user} by name, or \"they\": you have not been told whether {user} is a man or a woman, or what "
        "{user} is like, so decide neither. Nothing about what happens next."), 700),
    "first_mes": ("First message", (
        "Write the first message {name} sends to {user}: what they would really write or say to open, in their own "
        "voice, in the first person. One short paragraph, 20 to 60 words. Only {name}'s own words: no reply from "
        "{user}, no name in front, no quotation marks around it."), 800),
    "mes_example": ("Example lines", (
        "Write two short exchanges that show how {name} talks. Each is one line from {user} and {name}'s answer, "
        "written exactly like this, with a line that says only <START> before each exchange:\n<START>\n"
        "{user}: what they say\n{name}: what {name} answers\n{name}'s answers are in their own voice, 15 to 50 "
        "words each, and on two different subjects."), 1600),
    "looks": ("Looks", (
        "Describe how {name} looks, for an image generator: a comma-separated list of short tags and nothing else. "
        "Their sex and age, hair, eyes, build, and what they usually wear. 10 to 18 tags. No name, no sentences, "
        "nothing about their character."), 400),
}

SYSTEM = """You are helping {user} write a character for a long-running conversation. The character is {name}.
You write one part of the character's card at a time. Reply with that part only: no heading, no label, no notes about what you wrote, no offer to change it.
Keep to what {user} has asked for and to the parts already written. Where they leave something open, decide it, and be specific: a named town, a particular job, an age, real details. Ordinary lives are fine."""

_LABEL = re.compile(r"(?i)^\s*(?:\*\*|#+\s*)?(?:description|personality|scenario|situation|first message|greeting|"
                    r"example (?:lines|messages|dialogue)|looks|appearance|tags)\s*(?:\*\*)?\s*[:\-]\s*(?:\*\*)?\s*")


def ask(name: str, idea: str, part: str, so_far: dict, user: str) -> tuple[str, str]:
    """What the model is sent for one part: (system, user)."""
    written = [f"## {PARTS[p][0]}\n{so_far[p].strip()}" for p in PARTS if p != part and str(so_far.get(p) or "").strip()]
    said = [f"## What {user} wants\n{idea.strip() or '(nothing more than the name: make them somebody worth knowing)'}"]
    if written:
        said.append("# Already written\n" + "\n\n".join(written))
    current = str(so_far.get(part) or "").strip()
    if current:
        said.append(f"## The {PARTS[part][0].lower()} as it stands, to be written again differently\n{current}")
    said.append("# Now write\n" + PARTS[part][1].format(name=name, user=user))
    return SYSTEM.format(name=name, user=user), "\n\n".join(said)


def tidy(text: str, part: str, name: str, user: str) -> str:
    """The part as the model wrote it, without what it put around it."""
    text = re.sub(r"(?s)^\s*```[a-z]*\n(.*?)\n?```\s*$", r"\1", text.strip())
    text = re.sub(r"^\s*#+[^\n]*\n+", "", text)          # a heading on a line of its own
    text = _LABEL.sub("", text).strip()
    if part == "mes_example":
        # Only the lines of the two speakers, and the marks between exchanges.
        kept = [l.strip() for l in text.splitlines()
                if re.match(rf"(?i)\s*(?:<START>|{re.escape(name)}\s*:|{re.escape(user)}\s*:)", l)]
        text = "\n".join(kept) if any(":" in l for l in kept) else text
    elif part == "first_mes":
        text = re.sub(rf"(?i)^\s*{re.escape(name)}\s*:\s*", "", text)
        text = re.split(rf"(?im)^\s*{re.escape(user)}\s*:", text)[0].strip()      # not their answer too
    elif part == "looks":
        text = ", ".join(t.strip(" .") for t in re.split(r"[,\n]+", text) if t.strip(" ."))
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'" and text.count(text[0]) == 2:
        text = text[1:-1].strip()
    return text[:PARTS[part][2]].strip()


MINI = """You write a mini card for {name}, a person in a fictional world: just enough for them to join a conversation. Reply with these four lines and nothing else, each beginning with its word:
Looks: age, build, face and what they usually wear, in one short sentence.
Manner: how they are with people, and what they want, in one or two short sentences.
Talks: how they speak: their turns of phrase, how much they say, what they steer clear of. One short sentence.
Says: two things {name} might say, in quotation marks, in their own voice and on different subjects.
Keep to what is given. Where it leaves something open, decide it, and be specific."""
STRANGER = " Nothing about {user}, a real person {name} does not know much of."


def mini(model, name: str, idea: str, user: str, knows: bool = False) -> str:
    """Have the model write a mini card in one go: a few lines on how somebody looks, is and talks.
    `knows` is whether something is written of what is between them and the user."""
    text = model.complete("mini", (MINI if knows else MINI + STRANGER).format(name=name, user=user), idea + f"\n\n# Now write {name}'s mini card").text
    text = re.sub(r"[*#`]+", "", text)
    kept = [" ".join(l.split()) for l in text.splitlines() if l.strip()]
    first = next((i for i, l in enumerate(kept) if re.match(r"(?i)(looks|manner|talks|says)\s*:", l)), None)
    text = "\n".join(kept[first:] if first is not None else kept)       # not what was said before it began
    if len(text) < 20:
        raise ValueError("the model wrote nothing for that")
    if len(text) > 1200:
        text = text[:1200].rsplit("\n" if "\n" in text[600:1200] else " ", 1)[0]
    return text


def write(model, name: str, idea: str, part: str, so_far: dict, user: str) -> str:
    """Have the model write one part of a card. ValueError if it came back with nothing."""
    system, said = ask(name, idea, part, so_far, user)
    text = tidy(model.complete("card", system, said).text, part, name, user)
    if not text:
        raise ValueError("the model wrote nothing for that")
    return text


def card_file(name: str, parts: dict, user: str, world: str = "") -> dict:
    """The card as a V2 card file. The user's name is written {{user}}, so whoever adds the
    character is called by the name they give then. `world` lets them reach the others of that world."""
    swap = lambda text: re.sub(rf"\b{re.escape(user)}\b", "{{user}}", text) if user and user != "the user" else text
    data = {p: swap(str(parts.get(p) or "").strip()) for p in PARTS if p != "looks"}
    looks = " ".join(str(parts.get("looks") or "").split())
    ours = {"looks": looks, "world": " ".join(world.split())}
    return {"spec": "chara_card_v2", "spec_version": "2.0",
            "data": {"name": name, **data, "extensions": {"pach": {k: v for k, v in ours.items() if v}}}}
