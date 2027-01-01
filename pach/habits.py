"""Habits to drop: things a character has fallen into doing or saying in every message.

A model writes each reply by carrying on from the conversation it is shown, and nothing in that
conversation is a stronger example than the character's own earlier lines. Tug at a sleeve twice
and the transcript says "she tugs at her sleeve in every message"; the model obliges, and each
repeat makes the next one surer. Telling a small model to stop does little. What works is taking
the examples away, which is what this does: the phrases on a character's list are cut from her
earlier lines as the model is shown them, and from whatever she writes next.

A phrase is matched loosely: "tugs at her shirt" also finds "tugging on the hem of her shirt".
"""
from __future__ import annotations

import re

MOST = 40                 # phrases on one character's list
REST = 5                  # replies a phrase she has just repeated is kept out of
RESTING = 24              # phrases resting at once, at most
LOOK_BACK = 12            # of her latest lines read for habits to suggest
_SMALL = set("a an and at by for from her his in into its my of on onto over the their to up with your".split())
_COMMON = set("""about after again also and another are back been before being but can could did does down for from
get gets going had has have her here him his how into its just know like little more much not now one only our out
over really she some still than that the their them then there these they thing think this those through time too
was way well were what when where which while will with would you your""".split())


def parse(text: str | None) -> list[str]:
    """The phrases on a list, as typed: one to a line."""
    seen, out = set(), []
    for line in re.split(r"[\n;]+", str(text or "")):
        phrase = " ".join(line.strip(" \t-*•\"'").split())
        if phrase and phrase.lower() not in seen:
            seen.add(phrase.lower())
            out.append(phrase)
    return out


def check(text: str) -> str:
    """A list as it is kept, or ValueError saying what is wrong with it."""
    phrases = parse(text)
    if len(phrases) > MOST:
        raise ValueError(f"that is {len(phrases)} habits, and {MOST} is the most one character can have")
    for p in phrases:
        if len(p) > 80:
            raise ValueError(f'"{p[:40]}..." is too long: a few words each, 80 characters at most')
        if not re.search(r"[a-zA-Z]{3}", p):
            raise ValueError(f'"{p}" has no word in it to look for')
    return "\n".join(phrases)


def _stem(word: str) -> str:
    """A word with its ending off, so that tug, tugs, tugged and tugging are one word."""
    w = word.lower()
    for end in ("ing", "ed", "es", "s"):
        if len(w) - len(end) >= 3 and w.endswith(end) and not w.endswith("ss"):
            w = w[:-len(end)]
            if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "aeiouls":
                w = w[:-1]              # tugg -> tug
            break
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]                      # glance -> glanc, which glancing also starts with
    return w


def pattern(phrase: str) -> re.Pattern | None:
    """What finds a phrase in a line: its words in order, whatever their endings, with a few others
    allowed between them."""
    words = re.findall(r"[A-Za-z0-9']+", phrase)
    kept = [w for w in words if w.lower() not in _SMALL]
    if len(kept) < min(2, len(words)):
        kept = words                    # "looks at her": nothing would be left to tell it by
    if not kept:
        return None
    parts = [re.escape(_stem(w)) + r"[a-z']*" if len(w) > 3 else re.escape(w.lower()) for w in kept]
    return re.compile(r"\b" + r"\b(?:[ \t]+[\w']+){0,5}?[ \t]+".join(parts) + r"\b", re.I)


def _patterns(phrases: list[str]) -> list[re.Pattern]:
    return [p for p in map(pattern, phrases) if p]


_SENTENCE = re.compile(r'(?<=[.!?…])["”]?\s+')
_QUOTED = re.compile(r'("[^"\n]*"|“[^”\n]*”)')


def _other_half(sentence: str, found) -> str:
    """What stands by itself of a sentence once the habit in it is gone: "My heart flutters as I open the
    crate" is "I open the crate". Nothing, where it does not come apart like that."""
    bare = sentence.rstrip(".!?… ")
    halves = [h.strip(" ,") for h in _JOIN.split(bare)]
    kept = [h for h in halves if len(h.split()) >= 2 and not _CUT_OFF.match(h) and not found(h)]
    if len(halves) < 2 or not kept:
        return ""
    half = _LEANS.sub("", kept[0])
    return half[:1].upper() + half[1:] + sentence[len(bare):].rstrip()


def _narration(text: str, found) -> str:
    """Take a habit out of a stretch with nothing spoken in it: the clause it is in, when there are
    others around it, else the sentence."""
    out = []
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        if not found(sentence):
            out.append(sentence)
            continue
        half = _other_half(sentence, found)
        if half:
            out.append(half)
            continue
        end = re.search(r"[.!?…]+$", sentence.rstrip())
        clauses = re.split(r"\s*(?:,|;|—|–| - )\s*", sentence.rstrip(".!?… "))
        left = [c for c in clauses if c.strip() and not found(c)]
        # What is left has to stand up by itself: "she says" does, "and then" does not.
        if left and len(left) < len(clauses) and len(" ".join(left).split()) >= 2:
            first = re.sub(r"^(?:and|but|then)\s+(?=\S)", "", left[0], flags=re.I)     # what it joined on to is gone
            first = first[0].upper() + first[1:]
            joined = first + "".join((" " if re.match(r"(?:and|but|then)\b", c) else ", ") + c for c in left[1:])
            out.append(joined + (end.group(0) if end else ""))
    return " ".join(out)


def strip(text: str, phrases: list[str], exact: list[str] = ()) -> str:
    """A line with the habits on the list taken out of it. Speech around them is kept. Phrases
    given as `exact` are found only word for word."""
    patterns = _patterns(phrases) + [re.compile(r"\b" + r"\W+".join(map(re.escape, re.findall(r"[\w']+", p))) + r"\b", re.I)
                                    for p in exact if re.search(r"\w", p)]
    if not patterns or not text:
        return text
    found = lambda s: any(p.search(s) for p in patterns)
    if not found(text):
        return text

    def action(m: re.Match) -> str:
        inner = _narration(m.group(1), found).strip()
        return f"*{inner}*" if inner else ""

    paragraphs = []
    for para in text.split("\n"):
        if not found(para):
            paragraphs.append(para)
            continue
        para = re.sub(r"\*([^*\n]+)\*", action, para)
        pieces = re.split(r"(\*[^*\n]+\*)", para)
        for i, piece in enumerate(pieces):
            if piece.startswith("*") or not found(piece):
                continue
            bits = _QUOTED.split(piece)
            if len(bits) == 1:
                pieces[i] = _narration(piece, found)
                continue
            for j, bit in enumerate(bits):
                if not found(bit):
                    continue
                if j % 2:               # said aloud: the sentence goes, the rest of the speech stays
                    said = " ".join(s for s in _SENTENCE.split(bit[1:-1]) if not found(s)).strip()
                    bits[j] = f"{bit[0]}{said}{bit[-1]}" if said else ""
                else:
                    kept = _narration(bit, found).strip()
                    lead = " " if bit[:1].isspace() and kept else ""
                    bits[j] = lead + kept + (" " if bit[-1:].isspace() and kept else "")
            pieces[i] = "".join(bits)
        para = "".join(pieces)
        para = re.sub(r"\s+([,.!?;])", r"\1", para)
        para = re.sub(r"^[\s,;]+|[\s,;]+$", "", re.sub(r"[ \t]{2,}", " ", para))
        if para.strip(' ,;.*"'):
            paragraphs.append(para)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(paragraphs)).strip()


def _runs(text: str) -> list[list[str]]:
    """A line as runs of words, broken wherever there is punctuation: a phrase is found inside one."""
    return [re.findall(r"[A-Za-z0-9']+", run) for run in re.split(r'[.!?…,;:—–\n*"“”()]+| - ', text)]


def repeated(reply: str, earlier: list[str], names: tuple[str, ...] = (), topic: str = "", most: int = 4) -> list[str]:
    """Phrases in a reply that one of her last few replies also had, word for word, the longest
    first. Three words at least, one of them a word with something to it. What the conversation is
    about does not count: a thing the user has just named is bound to be named again."""
    skip = {_stem(w) for n in names for w in re.findall(r"[A-Za-z']+", n)}
    about = {_stem(w) for w in re.findall(r"[A-Za-z']+", topic)}
    before = [" " + " ".join(w.lower() for w in run) + " " for line in earlier for run in _runs(line)]
    weak = lambda w: w in _SMALL or w in _COMMON or _stem(w) in skip or w in ("she", "he", "they", "you", "i", "it")
    found: list[tuple[int, int, int, list[str]]] = []
    for r, run in enumerate(_runs(reply)):
        low = [w.lower() for w in run]
        for n in range(min(6, len(low)), 2, -1):
            for i in range(len(low) - n + 1):
                if any(r == fr and i < fi + fn and fi < i + n for fr, fi, fn, _ in found):
                    continue            # inside a longer one already taken
                gram = low[i:i + n]
                if not any(f" {' '.join(gram)} " in b for b in before):
                    continue
                a, z = 0, n             # "she tugs at her shirt and": the tugging is what repeats
                while z - a > 3 and weak(gram[a]):
                    a += 1
                while z - a > 3 and gram[z - 1] in _SMALL:
                    z -= 1
                solid = [w for w in gram[a:z] if len(w) >= 4 and not weak(w)]
                if solid and not any(_stem(w) in about for w in solid) and gram[a] not in _SMALL and gram[z - 1] not in _SMALL:
                    found.append((r, i, n, run[i + a:i + z]))
    found.sort(key=lambda f: (-len(f[3]), f[0], f[1]))
    out: list[str] = []
    for _, _, _, words in found:
        phrase = " ".join(words)
        if phrase.lower() not in (o.lower() for o in out):
            out.append(phrase)
    return out[:most]


def rest(store, cid: int, text: str, earlier: list[str], names: tuple[str, ...] = (), topic: str = "",
         counts: bool = True) -> None:
    """She has just said `text`. Phrases already resting are one reply nearer to being let back,
    and any phrase in it that one of her last few lines also had goes to rest."""
    if counts:
        store.a_reply_rested(cid)
    again = repeated(text, [e for e in earlier if e][-4:], names, topic)
    if again:
        store.rest_phrases(cid, again, REST)


def _acts(text: str) -> str:
    """What a line has her doing, as far as it can be told from what she says: what is between
    asterisks and what is outside the quotation marks. A line with neither is read whole."""
    if "*" not in text and not _QUOTED.search(text):
        return text
    return " . ".join(re.findall(r"\*([^*\n]+)\*", text) + [_QUOTED.sub(" . ", re.sub(r"\*[^*\n]+\*", " . ", text))])


# Stock ways of saying how something feels. A post may well name the same ship or the same street as the one
# before; a heart that flutters in both is the model's habit and not her life.
_BODY = {_stem(w) for w in """heart hearts pulse stomach butterflies breath spine shiver shivers goosebumps flutter
    flutters tingle tingles thrill pang excitement anticipation warmth""".split()}
# In a post, which is no one's half of a conversation, the plainer names of a feeling are worn out as fast.
_FELT = _BODY | {_stem(w) for w in """thrilled excited nervousness nerves anxiety dread joy delight happiness contentment
    satisfaction pride relief gratitude longing nostalgia sadness smile smiles smiling grin grinning sigh feeling sense
    emotion emotions""".split()}
POSTS = 12                # of her latest posts, those a new one is held against


def stock(posts: list[str], names: tuple[str, ...] = (), said: list[str] = (), topic: str = "") -> list[str]:
    """Stock feelings that two or more of her latest posts share, or of the things she has `said` lately,
    or one of each, whatever the endings: "heart flutters". Of what is said only the bodily ones count,
    since people do ask each other how they are feeling, and none that the talk is about (`topic`)."""
    about = {_stem(w) for w in re.findall(r"[A-Za-z']+", topic) if len(w) >= 4}
    skip = {_stem(w) for n in names for w in re.findall(r"[A-Za-z']+", n)}
    posts, said = list(posts)[-POSTS:], [l for l in said if l][-LOOK_BACK:]
    telling = _BODY if said else _FELT
    seen: dict[tuple[str, str], set[int]] = {}
    shown: dict[tuple[str, str], str] = {}
    for at, line in enumerate([*posts, *said]):
        for run in _runs(line):
            # Pairs of words that mean something, near each other: "heart is all a flutter" and "heart flutters".
            solid = [(i, w.lower(), _stem(w)) for i, w in enumerate(run)
                     if len(w) >= 4 and w.lower() not in _COMMON and w.lower() not in _SMALL and _stem(w) not in skip]
            for (i, a, one), (k, b, two) in zip(solid, solid[1:]):
                if k - i <= 3 and one != two and {one, two} & telling and not {one, two} & about:
                    seen.setdefault((one, two), set()).add(at)
                    shown.setdefault((one, two), f"{a} {b}")
    return [shown[pair] for pair, lines in seen.items() if len(lines) >= 2]


def forms(posts: list[str], phrases: list[str]) -> list[str]:
    """How these phrases were actually written there, for a model server that is asked not to write them."""
    return sorted({m.group(0).lower() for p in _patterns(phrases) for post in posts for m in p.finditer(post)})


_JOIN = re.compile(r"\s+(?:(?:as|when|while|whenever|because|since|and)\s+(?=(?:I|my|the|we|he|she|they|it|a|an|his|her|their|our)\b|(?-i:[A-Z]))|with\s+(?=my\b)"
                   r"|(?=(?:at the (?:thought|idea|prospect)|every time)\b))", re.I)
_LEANS = re.compile(r"(?i)^(?:as|when|while|whenever|because|since|and|with)\s+(?=(?:I|my|the|we|he|she|they|it|a|an|his|her|their|our)\b|(?-i:[A-Z]))")
_HANGS = re.compile(r"(?i)^(?!(?:morning|evening|nothing|something|everything|anything|during|king|spring)\b)[a-z]+ing\b")
_CUT_OFF = re.compile(r"(?i)^(?:at the|every time)\b")


def lean(text: str, phrases: list[str], exact: list[str] = ()) -> str:
    """A post with these phrases taken out, and what happened kept: "My heart flutters with excitement as
    I open the crate" is "I open the crate". Nothing, if nothing else was in it."""
    if not text or strip(text, phrases, exact) == text:
        return text
    out = []
    for sentence in re.split(r"(?<=[.!?…])\s+", text):
        if strip(sentence, phrases, exact) != sentence:
            sentence = strip(sentence, phrases, exact)
            # "As I open the crate" and "Knowing I can make it" leaned on what is gone.
            sentence = _LEANS.sub("", sentence)
            sentence = "" if _HANGS.match(sentence) else sentence[:1].upper() + sentence[1:]
        if len(sentence.split()) >= 2:
            out.append(sentence)
    return " ".join(out)


def suggest(lines: list[str], phrases: list[str] = (), names: tuple[str, ...] = (), most: int = 8) -> list[dict]:
    """Phrases that keep coming back in her latest lines and are not on the list yet, the commonest
    first: {"phrase", "count", "of"}. Three lines out of the last dozen is the least that counts."""
    lines = [l for l in lines if l and l.strip()][-LOOK_BACK:]
    need = max(3, -(-len(lines) // 3))
    if len(lines) < need:
        return []
    known = _patterns(list(phrases))
    skip = {_stem(w) for n in names for w in re.findall(r"[A-Za-z']+", n)}
    seen: dict[tuple, set[int]] = {}
    shown: dict[tuple, str] = {}
    for at, line in enumerate(lines):
        for run in re.split(r"[.!?…,;:—–\n]+| - ", _acts(line)):
            words = re.findall(r"[A-Za-z']+", run)
            stems = [_stem(w) for w in words]
            for n in range(2, 6):
                for i in range(len(words) - n + 1):
                    gram = tuple(stems[i:i + n])
                    low = [w.lower() for w in words[i:i + n]]
                    solid = [w for w, s in zip(low, gram) if len(w) >= 4 and w not in _COMMON and s not in skip]
                    if len(solid) < 2 or low[0] in _SMALL or low[-1] in _SMALL or low[0] in ("and", "but", "then"):
                        continue
                    seen.setdefault(gram, set()).add(at)
                    shown.setdefault(gram, " ".join(words[i:i + n]))
    often = sorted(((len(v), len(k), k) for k, v in seen.items() if len(v) >= need), reverse=True)
    out: list[dict] = []
    taken: list[tuple] = []
    for count, _, gram in often:
        phrase = shown[gram]
        pairs = lambda g: {g[i:i + 2] for i in range(len(g) - 1)}
        mine = pattern(phrase)
        # One habit is offered once: not again as a longer or shorter run of the same words, and
        # not when it is on the list already in other words.
        if (any(pairs(gram) & pairs(t) for t in taken) or any(p.search(phrase) for p in known)
                or (mine and any(mine.search(p) for p in phrases))):
            continue
        taken.append(gram)
        out.append({"phrase": phrase.lower() if not phrase.isupper() else phrase, "count": count, "of": len(lines)})
        if len(out) >= most:
            break
    return out


def _labels(names) -> str:
    """The ways a name is written as a speaker's label: in full, or by its first word."""
    out = []
    for n in names:
        n = (n or "").strip()
        for form in (n, n.split()[0] if n.split() else ""):
            if form and form.lower() not in (o.lower() for o in out):
                out.append(form)
    return "|".join(re.escape(o) for o in sorted(out, key=len, reverse=True))


def own_words(raw: str, name: str, others=(), keep: bool = False) -> str:
    """A reply as only what she said. A model shown a transcript writes like one: it labels its own
    line ("Ada:", "I:", "**Ada:**"), and sometimes goes on to write the next speaker's line under
    their name. Her own label is taken off wherever a line starts with one. Everything from a line
    that starts with someone else's label is dropped, since those words are not hers to write.

    `keep`: when the whole reply sits under someone else's label, keep the words and drop only the
    label, for when there is no asking again."""
    wrap, mark = r"[ \t]*[*_\"“”']{0,3}\[?", r"\]?[*_\"”']{0,3}(?:[ \t]*\([^)\n]{1,60}\))?[*_]{0,3}[ \t]*:[*_]{0,3}[ \t]*"
    mine = re.compile(rf"(?im)^{wrap}(?:{_labels([name])}|I|Me|Myself|\{{\{{char\}}\}}|Assistant|AI){mark}")
    theirs = re.compile(rf"(?im)^{wrap}(?:{_labels([*others, 'User', 'Human', '{{user}}'])}){mark}")
    text = raw.strip()
    for _ in range(3):                               # "Ada: I: ..." has been seen
        text = mine.sub("", text).strip()
    found = theirs.search(text)
    if found:
        before = text[:found.start()].strip()
        if not before and keep:
            return own_words(theirs.sub("", text, count=1), name, others)
        text = before
    return text


_FIRST_PERSON = r"I|me|my|mine|myself|we|us|our"
# What a story tells somebody doing as they speak. Of anybody, not only of one already in asterisks.
_STAGE = (r"(?:smiles|grins|nods|laughs|chuckles|giggles|sighs|shrugs|blushes|winks|frowns|smirks|pauses|leans|glances|"
          r"tilts|raises|reaches|steps|turns|gestures|gazes|hesitates|(?:looks|sits|stands|walks) (?:up|down|over|back|away|at|to|toward|towards))")
_IN_QUOTES = re.compile(r"[\"“][^\"”\n]*[\"”]?")


def own_line(raw: str, name: str, others=(), not_theirs: str = "") -> tuple[str, str]:
    """A reply in company as only what this one of them said and did: (the words, whose line it was
    instead). `own_words` goes by labels. A model also slips into somebody else without one: it tells
    what they do (`*Emma smiles.* "Of course."`), or speaks to the very one it is meant to be ("Noah,
    sit down"). From the line where it does, the words are not theirs; when that is the first line
    there are none left, and the second value says who was written instead. `not_theirs` is a pronoun they
    are not told of by: a reply that opens by telling what "she" does is not a man's. "She is right, you
    know" is him speaking of her, and stays."""
    first = lambda n: (n.split() or [""])[0].lower()
    others = [o for o in others if o and o.strip() and o.lower() != name.lower()]
    text = own_words(raw, name, others)
    if not text:
        found = re.match(rf"(?i)[\s*_\"“”'\[]*({_labels(others)})\b", raw) if others else None
        return "", found.group(1) if found else ""
    # Somebody of the same first name cannot be told from them by it.
    apart = [o for o in others if first(o) != first(name)]
    if apart:
        doing = re.compile(rf"(?im)^[ \t]*(?:[*_]{{1,3}}(?P<a>{_labels(apart)})[ \t]+\w[^*_\n]*"
                           rf"|(?P<b>{_labels(apart)})[ \t]+(?:\w+ly[ \t]+)?\w+(?:s|ed)\b[^\"“\n]*(?=[\"“]))")
        theirs = re.compile(rf"(?i)\b(?:{_FIRST_PERSON}|{_labels([name])})\b")
        for m in doing.finditer(text):
            if not theirs.search(_IN_QUOTES.sub("", m.group(0))):      # "*Bo laughs, and I with him.*" is hers
                text = text[:m.start()].strip()
                if not text:
                    return "", m.group("a") or m.group("b")
                break
    if not_theirs:
        m = re.match(rf"(?i)[*_]{{1,3}}(?:{not_theirs})[ \t]+\w[^*_\n]*|(?:{not_theirs})[ \t]+(?:\w+ly[ \t]+)?(?:\w+(?:s|ed)\b"
                     rf"[^\"“\n]*(?=[\"“])|(?:{_STAGE})\b[^.!?\n]*)", text)
        if m and not re.search(rf"(?i)\b(?:{_FIRST_PERSON}|{_labels([name])})\b", _IN_QUOTES.sub("", m.group(0))):
            return "", "somebody else"
    if len(apart) == len(others):
        speech = re.sub(r"\*[^*\n]*\*", " ", text).strip().lstrip("\"“”' ")
        called = _labels([name])
        if re.match(rf"(?i)(?:(?:hey|hi|hello|oh|well|thanks|thank you|yes|no)[ ,]+)?(?:{called})[,!?](?!\s+(?:and|here)\b)", speech) \
                or re.search(rf"(?i)(?<!\bme)(?<!\bI)(?<!\bmyself),[ \t]+(?:{called})[.!?]", speech):
            return "", "somebody else"
    return text, ""
