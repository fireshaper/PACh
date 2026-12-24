"""Lorebook entries that what was said is about, though none of their trigger words was said.

An entry comes up when one of the words its author gave it is said. Those are few: "brother" and
"letter" for Callum. Asked about siblings, a character was shown nothing, and made something up. Here
the newest message is held against the entries themselves, and against everyday words for the same
subject. It fills only the room that the author's own words leave: see cards.match_lore.

Having the model write more trigger words for each entry was tried in December 2026, and left out. Of
70 questions written by somebody who had not seen this, the trigger words alone brought up the right
entry for 14, with the model's words added 18, and this way 41. The model's words on top of this found one more.
"""

from __future__ import annotations

import re

from . import memory
from .cards import CARD_LIMIT, card_block
from .tools import _COMMON

MOST = 2          # entries added to one reply this way
LEAST = 1.5       # what an entry has to score: one telling word is enough, one that many entries have is not
PIECE = 420       # characters of a long card's text brought up together, about

# Said in nearly any conversation, whatever it is about.
_ANYWHERE = frozenset("""day today tonight tomorrow yesterday morning evening night week time now later soon good bad nice fine great
okay well think feel feeling know like love want need talk tell say said ask hear see look come going life thing things stuff people
person man woman someone name work place home year years old new long little big hello hi hey thanks sorry yes no maybe really much
many lot way right does did done doing goes going gone made make makes were been than then such each both""".split())

# Each line is one subject: ways of asking about it, then a bar, then the words a card uses for it.
_TABLE = """
sibling brother sister | brother sister sibling twin
family relative folks parent kin | family mother father brother sister son daughter aunt uncle cousin niece nephew grandmother grandfather parent
mother mom mum mama | mother mom mum
father dad papa | father dad
parent folks | mother father parent
child children kid baby toddler son daughter | son daughter child children baby
niece nephew cousin aunt uncle | niece nephew cousin aunt uncle
wife husband spouse married marriage wedding divorce divorced ex girlfriend boyfriend partner dating single relationship romance | wife husband married wedding divorced ex girlfriend boyfriend partner split together custody
friend buddy mate pal friendship close trust | friend
animal pet creature wildlife | dog cat bird seal horse pet animal fish hen goat
dog puppy cat kitten | dog cat pet
grocery groceries food eat eating meal hungry dinner lunch breakfast supper restaurant cafe | supplies food diner cafe restaurant cook kitchen meal bakery
cook cooking recipe bake | cook kitchen bake recipe
drink drinking alcohol booze beer pub bar | bar pub whisky whiskey beer drink sober
job work career profession living employed employer employment | job contract company shop office wage
boss manager supervisor charge leader | boss manager president captain owner chief head
colleague coworker assistant helper staff team employee | crew deputy clerk mate engineer assistant colleague
pay paid salary wage earn income | paid wage salary contract money
money afford rich poor broke bank savings cost expensive price | money loan debt savings owe wage paid note
owe debt loan borrow lend mortgage | loan debt owe note lend
house home apartment flat live lives | house home cottage flat apartment cabin
town city village hometown area neighborhood neighbourhood | town city village harbour
neighbor neighbour neighbours | neighbour neighbor
visitor visit company lonely alone isolated | visit visitor tea guest
building built architecture | built tower building
history past background origin | built founded century year history
old record diary diaries journal document paper archive | logbook log diary journal letter archive notebook
letter mail post email write wrote message | letter mail post
book read reading novel story author library | book paperback library notebook novel
write writing writer poem poetry | notebook writing poem
music song sing singing band instrument guitar piano | music song guitar piano fiddle band tape
tape recording cassette voice | tape cassette recorded
film movie show television tv | film movie television
sick ill illness disease health doctor hospital medicine | ill sick doctor surgeon nurse hospital cancer
hurt pain painful ache injury injured wound limp walk walking leg | knee leg back scar injury surgeon stick wound
operation surgery surgeon | surgeon surgery
die died dead death dying killed passed grief funeral lost | died death funeral killed buried grave wreck
crash accident collision wreck | crash wreck accident
prison jail inside convicted criminal felony sentence time locked | prison jail inside months sentence parole
crime illegal law police cop trouble arrest arrested sheriff | sheriff police arrest hauling smuggling law
gang club biker crew | club members gang
car drive driving truck vehicle | car truck van bike motorcycle
motorcycle motorbike bike ride riding | bike motorcycle rides shovelhead
boat ship vessel sail sailing fly flying pilot | boat ship hauler freighter harbour captain
travel trip journey voyage route destination distance far | route crossing port journey road
sea ocean water beach swim swimming tide | sea tide causeway harbour slip
garden plant grow growing gardening flower vegetable | garden plant tomato seed orchard
farm farmer farming crop fruit | farm orchard grower field
robot machine gadget computer | drone robot machine
alien species race | alien humanoid species
army military soldier war navy weapon gun fight battle | warship navy soldier war service army
school teacher teach taught learn learned student study college education | school teacher schoolteacher taught university degree
church god religion religious faith pray belief | church priest faith prayer temple
hobby hobbies fun spare pastime relax | book garden bike music rebuild
job quit retire retired retirement | retired left
secret hiding hide truth | secret hidden never
fear afraid scared worry worried | afraid worry wonder
birthday age | born
"""


def words(text: str) -> set[str]:
    """The words of a text, plainly spelled: "siblings" and "sibling's" are both "sibling"."""
    out = set()
    for w in re.findall(r"[^\W_]+(?:['’][^\W_]+)*", text.lower()):
        w = re.sub(r"['’]s$", "", w)
        if len(w) > 4 and w.endswith("ies"):
            w = w[:-3] + "y"
        elif len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


_ASKED: dict[str, set[str]] = {}
for _line in _TABLE.strip().splitlines():
    _said, _means = (words(side) for side in _line.split("|"))
    for _w in _said:
        _ASKED.setdefault(_w, set()).update(_means)


def means(spoken) -> set[str]:
    """The words to look for when these are said, without the ones that were."""
    return set().union(*(_ASKED.get(w, ()) for w in spoken)) - set(spoken)


def beyond(card: dict) -> list[dict]:
    """The end of a card too long for a prompt, as entries. It is never in view otherwise."""
    whole = card_block(card, 10 ** 6)
    if len(whole) <= CARD_LIMIT:
        return []
    out, now, at = [], "", 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", whole):
        at = whole.index(sentence, at) + len(sentence)
        if at <= CARD_LIMIT:
            continue
        if now and len(now) + len(sentence) > PIECE:
            out.append(now)
            now = ""
        now += (" " if now else "") + sentence
    return [{"keys": [], "content": p, "constant": False} for p in out + [now] if p]


def near(card: dict, asked: str, names: str) -> list[dict]:
    """The entries closest to what was asked, best first. `names` are the character's and the user's:
    said all the time, so they tell nothing."""
    lore = card.get("lore", []) + beyond(card)
    if not lore or not asked.strip():
        return []
    said = words(asked)
    spoken = {w for w in said - _ANYWHERE - _COMMON - memory._SHORT - words(names) if len(w) > 2 and not re.search("['’]", w)}
    far = means(said - _ANYWHERE)
    held = [words(e["content"]) for e in lore]
    rare = lambda w: sum(w in h for h in held) <= 2
    scored = []
    for i, e in enumerate(lore):
        keys = words(" ".join(e["keys"]))
        score = (sum(2 if rare(w) else 1 for w in spoken & held[i]) + 2 * len(far & keys)
                 + sum(1.5 if rare(w) else 1 for w in (far & held[i]) - keys))
        if score >= LEAST:
            scored.append((-score, i))
    return [lore[i] for _, i in sorted(scored)]
