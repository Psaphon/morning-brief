"""Attribution check: who said a statement, who it is about, and who each person is.

Two checks on every written sentence, matched in code against the extraction's
``people`` and ``claims`` (no model call):

* ``misattribution`` — the sentence restates a claim but gives it to the wrong person:
  it names the claim's speaker alone for a statement about someone else, leaves the
  speaker out, or puts another known person in the speaker's place. "Someone else" is
  a known person; a claim whose subject is a topic ("noncitizen voting") needs only
  its speaker.
* ``no_role`` — the sentence names a person who has no role, neither in ``people`` nor
  in the sentence itself ("Tom Reed, the former governor, ..." or "Gov. Tom Reed ..."),
  nor in an earlier kept sentence of this text or of an earlier kept chunk. The writer
  gives a role on first mention only, so "Reed left ..." after "Gov. Tom Reed said ..."
  passes.

A failing sentence is dropped, never rewritten. Roles come from the article through
local extraction; nothing is looked up.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .grounding import _PARAGRAPH_SPLIT_RE, DroppedSentence, ValidationResult, split_sentences

REASONS = ("misattribution", "no_role")

# A claim is "restated" when a sentence shares this share of the claim's content words.
CLAIM_MATCH_SHARE = 0.6
MIN_CLAIM_WORDS = 2
MIN_SURNAME_LEN = 3

_WORD_RE = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")
_STOPWORDS = frozenset(
    "a an and are as at be been but by for from had has have he her his in is it its of on or "
    "she that the their them they this to was were which who whom will with said says".split()
)
_SPEECH_RE = re.compile(
    r"\b(?:said|says|say|told|tells|stated|states|claimed|claims|argued|argues|warned|warns|"
    r"announced|announces|insisted|insists|added|adds|noted|notes|called|calls|described|"
    r"describes|criticized|criticised|praised|blamed|denied|denies)\b",
    re.IGNORECASE,
)
_ACCORDING_RE = re.compile(r"\baccording to\b", re.IGNORECASE)
_TITLE_BEFORE_RE = re.compile(
    r"(?:[A-Z][\w'-]*\s+)*"
    r"(?:\b(?:Sen|Rep|Gov|Dr|Mr|Mrs|Ms|Sec|Gen|Col|Lt|Sgt|Atty|Prof)\.|"
    r"\b(?:Senator|Representative|Governor|President|Mayor|Chairman|Chairwoman|Chair|Secretary|"
    r"Minister|Judge|Justice|Director|Commissioner|Speaker|Professor|Doctor|CEO|CFO|CTO|"
    r"Chancellor|Premier|Sheriff|Captain|General|Coach|Dean|Leader|Whip|Spokesperson|"
    r"Spokesman|Spokeswoman|Officer|Executive|Founder|Attorney|Treasurer|Ambassador)\b)\s+(?:[A-Z][\w.'-]*\s+)*$"
)
_APPOSITIVE_AFTER_RE = re.compile(r",\s+(?:the |a |an |who |former |current |chief )?[a-z]")


_TITLE_END_RE = re.compile(r"\b(?:Sen|Rep|Gov|Dr|Mr|Mrs|Ms|Sec|Gen|Col|Lt|Sgt|Atty|Prof)\.$")


def _split(paragraph: str) -> list[str]:
    """Sentences of *paragraph*; a title abbreviation ("Sen.") does not end one."""
    out: list[str] = []
    for sentence in split_sentences(paragraph):
        if out and _TITLE_END_RE.search(out[-1]):
            out[-1] = f"{out[-1]} {sentence}"
        else:
            out.append(sentence)
    return out


@dataclass(frozen=True)
class Person:
    name: str
    role: str = ""


@dataclass(frozen=True)
class Claim:
    text: str
    speaker: str = ""
    subject: str = ""
    kind: str = "stated"
    neutral: str = ""


def people_from(items: Iterable[Mapping] | None) -> list[Person]:
    """``Person`` objects from extraction ``people`` dicts; malformed entries are skipped."""
    out: list[Person] = []
    for item in items or ():
        if isinstance(item, Mapping) and isinstance(item.get("name"), str) and item["name"].strip():
            role = item.get("role")
            out.append(Person(item["name"].strip(), role.strip() if isinstance(role, str) else ""))
    return out


def claims_from(items: Iterable[Mapping] | None) -> list[Claim]:
    """``Claim`` objects from extraction ``claims`` dicts; malformed entries are skipped."""
    out: list[Claim] = []
    for item in items or ():
        if not isinstance(item, Mapping) or not isinstance(item.get("text"), str):
            continue
        out.append(
            Claim(
                text=item["text"],
                speaker=str(item.get("speaker") or "").strip(),
                subject=str(item.get("subject") or "").strip(),
                kind=str(item.get("kind") or "stated"),
                neutral=str(item.get("neutral") or "").strip(),
            )
        )
    return out


def _name_forms(name: str) -> list[str]:
    """The full name, then the surname alone; both match a mention of that person."""
    parts = name.replace("’", "'").split()
    forms = [" ".join(parts)] if parts else []
    if len(parts) > 1 and len(parts[-1]) >= MIN_SURNAME_LEN:
        forms.append(parts[-1])
    return forms


def _mentions(sentence: str, name: str) -> list[tuple[int, int]]:
    """Spans where *name* (full or surname) appears as whole words in *sentence*."""
    text = sentence.replace("’", "'")
    spans: list[tuple[int, int]] = []
    for form in _name_forms(name):
        for m in re.finditer(rf"(?<!\w){re.escape(form)}(?!\w)", text, re.IGNORECASE):
            if not any(s <= m.start() < e or s < m.end() <= e for s, e in spans):
                spans.append((m.start(), m.end()))
    return sorted(spans)


def _same_person(a: str, b: str) -> bool:
    if not a or not b:
        return False
    a_forms = {f.lower() for f in _name_forms(a)}
    return any(f.lower() in a_forms for f in _name_forms(b))


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.replace("’", "'").lower()) if w not in _STOPWORDS}


def _restates(sentence: str, claim: Claim, names: Iterable[str]) -> bool:
    """True when *sentence* carries *claim*'s content (names excluded from the match)."""
    skip = {w for n in names for w in _content_words(n)}
    wanted = _content_words(claim.text) - skip
    if len(wanted) < MIN_CLAIM_WORDS:
        return False
    have = _content_words(sentence)
    return len(wanted & have) / len(wanted) >= CLAIM_MATCH_SHARE


def _sentence_speaker(sentence: str, spans: dict[str, list[tuple[int, int]]]) -> str | None:
    """The known person the sentence credits with the statement, or None if unclear.

    The speaker is the nearest person before the first speech verb ("Reed said ..."), or
    the first person after "according to".
    """
    according = _ACCORDING_RE.search(sentence)
    if according:
        after = [(s, n) for n, ss in spans.items() for s, _ in ss if s >= according.end()]
        return min(after)[1] if after else None
    verb = _SPEECH_RE.search(sentence)
    if not verb:
        return None
    before = [(e, n) for n, ss in spans.items() for _, e in ss if e <= verb.start()]
    return max(before)[1] if before else None


def check_misattribution(
    sentence: str, claims: Iterable[Claim], people: Iterable[Person] = ()
) -> bool:
    """True if *sentence* does not give a claim it restates to the wrong person.

    Only attributed claims (a speaker is known) are checked. A restated claim fails when
    the sentence leaves out the speaker, credits someone else, or, for a statement about
    another person, names the speaker without the subject. The subject counts as another
    person only when it is in *people* or speaks in another claim; extraction also puts
    topics there ("developers", "noncitizen voting"), which no sentence has to name.
    """
    people = list(people)
    claims = [c for c in claims if c.speaker]
    known = [p.name for p in people] + [c.speaker for c in claims]
    names = {p.name for p in people} | {n for c in claims for n in (c.speaker, c.subject) if n}
    for claim in claims:
        if not _restates(sentence, claim, [claim.speaker, claim.subject]):
            continue
        spans = {n: s for n in names if (s := _mentions(sentence, n))}
        speaker_named = any(_same_person(n, claim.speaker) for n in spans)
        if not speaker_named:
            return False
        credited = _sentence_speaker(sentence, spans)
        if credited is not None and not _same_person(credited, claim.speaker):
            return False
        about_other = (
            claim.subject
            and not _same_person(claim.subject, claim.speaker)
            and any(_same_person(claim.subject, k) for k in known)
        )
        if about_other and not any(_same_person(n, claim.subject) for n in spans):
            return False
    return True


def _has_role_in_sentence(sentence: str, name: str) -> bool:
    """True if the sentence gives *name* a role: an appositive or a title before the name."""
    text = sentence.replace("’", "'")
    for start, end in _mentions(sentence, name):
        if _TITLE_BEFORE_RE.search(text[:start]) or _APPOSITIVE_AFTER_RE.match(text[end:]):
            return True
    return False


def check_roles(sentence: str, people: Iterable[Person], introduced: Iterable[str] = ()) -> bool:
    """True if every known person named in *sentence* has a role.

    The role may come from ``people``, the sentence itself, or an earlier sentence that
    gave it (*introduced*: names whose role an earlier kept sentence stated).
    """
    introduced = set(introduced)
    for person in people:
        if person.role.strip() or person.name in introduced:
            continue
        if not _mentions(sentence, person.name):
            continue
        if not _has_role_in_sentence(sentence, person.name):
            return False
    return True


def first_failure(
    sentence: str,
    people: list[Person],
    claims: list[Claim],
    introduced: Iterable[str] = (),
) -> str | None:
    """The first failing check's reason (one of ``REASONS``), or None."""
    if not check_misattribution(sentence, claims, people):
        return "misattribution"
    if not check_roles(sentence, people, introduced):
        return "no_role"
    return None


def validate_attribution(
    text: str,
    people: Iterable[Mapping] | Iterable[Person] | None,
    claims: Iterable[Mapping] | Iterable[Claim] | None,
    earlier: Iterable[str] = (),
) -> ValidationResult:
    """Check each sentence of *text*; drop those that misattribute or name someone roleless.

    *people* and *claims* are extraction dicts or ``Person`` / ``Claim`` objects.
    *earlier* is text the reader has already seen in this section (kept chunks): a role
    given there covers later mentions here.
    """
    people_list = [p for p in (people or ()) if isinstance(p, Person)] + people_from(
        [p for p in (people or ()) if not isinstance(p, Person)]
    )
    claim_list = [c for c in (claims or ()) if isinstance(c, Claim)] + claims_from(
        [c for c in (claims or ()) if not isinstance(c, Claim)]
    )
    result = ValidationResult()
    paragraphs: list[str] = []
    introduced = {
        p.name
        for prior in earlier
        for sentence in _split(prior)
        for p in people_list
        if _has_role_in_sentence(sentence, p.name)
    }
    for paragraph in _PARAGRAPH_SPLIT_RE.split(text):
        kept_here: list[str] = []
        for sentence in _split(paragraph):
            reason = first_failure(sentence, people_list, claim_list, introduced)
            if reason is None:
                kept_here.append(sentence)
                result.kept.append(sentence)
                # Only a kept sentence introduces: a dropped one never reaches the reader.
                introduced |= {
                    p.name for p in people_list if _has_role_in_sentence(sentence, p.name)
                }
            else:
                result.dropped.append(DroppedSentence(sentence, reason))
        if kept_here:
            paragraphs.append(" ".join(kept_here))
    result.text = "\n\n".join(paragraphs)
    return result


def check_chunk_attribution(
    text: str,
    people: Iterable[Mapping] | Iterable[Person] | None,
    claims: Iterable[Mapping] | Iterable[Claim] | None,
    earlier: Iterable[str] = (),
) -> str | None:
    """The first failure reason of *text*, or None when every sentence passes."""
    result = validate_attribution(text, people, claims, earlier)
    return result.dropped[0].reason if result.dropped else None
