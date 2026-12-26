"""Deterministic corrections to LLM profile output, checked against the resume text itself.

A small local model reliably gets the gist of a resume but makes a few repeatable mistakes:
splitting a three-part name as first + last, copying the prompt's placeholder URL, skipping
links, and leaving ``currently_working_here`` false on "Jan 2021 - Present" roles. Each of these
facts is plainly visible in the text, so we fix them here without guessing: every correction
needs direct evidence in ``resume_text``.
"""

from __future__ import annotations

from datetime import date
import re
from typing import TYPE_CHECKING
from difflib import SequenceMatcher
from urllib.parse import urlparse

from app.profile_schemas import (
    AUTOFILL_MAX_SECONDARY_SKILLS,
    EXP_EMPLOYMENT_OPTIONS,
    KEY_OUTCOMES_MAX_CHARS,
    MAX_PRIMARY_SKILLS,
    MAX_TARGET_ROLES,
    BONCProfileExtraction,
    EducationItem,
    LanguageItem,
    Skills,
    SocialLink,
    _match_enum,
    platform_from_url,
    sync_job_profile,
)

if TYPE_CHECKING:  # pragma: no cover
    from app.services.field_memory import FieldMemory

_MAX_SOCIAL_LINKS = 10
_NAME_SCAN_LINES = 15
_ENTRY_WINDOW_CHARS = 300

# Profile sites worth adding even when the model skipped them. Company or project URLs in
# experience descriptions are deliberately not added.
_PROFILE_DOMAINS = (
    "linkedin.com", "github.com", "gitlab.com", "instagram.com", "facebook.com", "twitter.com",
    "x.com", "dribbble.com", "behance.net", "medium.com", "stackoverflow.com", "kaggle.com",
    "leetcode.com",
)
_SCHEME_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{},;|]+", re.IGNORECASE)
_BARE_PROFILE_RE = re.compile(
    r"(?<![@\w.\-/])(?:www\.)?(?:" + "|".join(re.escape(d) for d in _PROFILE_DOMAINS) + r")/[^\s<>\"'()\[\]{},;|]+",
    re.IGNORECASE,
)
_NAME_WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'\-]*\.?$")
# A date range "<year> - <end>": the end is a date, a month name, or an ongoing word.
_DATE_RANGE_RE = re.compile(
    r"\b(?:19|20)\d{2}\s*(?:-|–|—|to|till)\s*(\d{1,2}/(?:19|20)\d{2}|(?:19|20)\d{2}|[A-Za-z]+(?:\s+date)?)",
    re.IGNORECASE,
)
_ONGOING_ENDS = {"present", "current", "currently", "now", "ongoing", "today", "till date", "to date"}


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------
def _display_case(word: str) -> str:
    return word.capitalize() if word.isupper() and len(word) > 1 else word


def _name_lines(text: str) -> list[list[str]]:
    """Words of the short heading-like lines (2-4 name words) among the resume's first lines."""
    out: list[list[str]] = []
    seen = 0
    for raw in text.splitlines():
        line = raw.strip().strip("#*").strip()
        if not line:
            continue
        seen += 1
        if seen > _NAME_SCAN_LINES:
            break
        words = line.split()
        if 2 <= len(words) <= 4 and len(line) <= 40 and all(_NAME_WORD_RE.match(w) for w in words):
            out.append(words)
    return out


def _close_spelling(a: str, b: str) -> bool:
    """A letter or so apart ("Meeraz" for "Meeraj"): same first letter, similar length and letters."""
    return (len(a) >= 4 and len(b) >= 4 and a[0] == b[0] and abs(len(a) - len(b)) <= 2
            and SequenceMatcher(None, a, b).ratio() >= 0.8)


def _find_name_line(text: str, first_name: str, last_name: str | None = None) -> list[str] | None:
    """Words of the first short heading-like line that starts with ``first_name``. Else, with
    ``last_name``, the line ending in it whose first word is a close spelling of ``first_name``:
    the model sometimes changes a letter of the name ("Meeraz Valde" for "MEERAJ VALDE")."""
    target = first_name.strip().lower()
    lines = _name_lines(text)
    for words in lines:
        if words[0].rstrip(".").lower() == target:
            return words
    last = (last_name or "").split()
    if last:
        for words in lines:
            if (words[-1].rstrip(".").lower() == last[-1].lower()
                    and _close_spelling(words[0].rstrip(".").lower(), target)):
                return words
    return None


def _join_letter_spaced_name(profile: BONCProfileExtraction, text: str) -> None:
    """A heading written with spaced letters ("R O W A N  E  T A L L I S") can come back letter by
    letter: "R O W A N" | "E" | "T A L L I S". Join each part into its word, but only when the whole
    name is single letters (6 or more) and the resume writes it so: initials ("K V S Raman") stay."""
    b = profile.basic_details
    parts = [(b.first_name or "").split(), (b.middle_name or "").split(), (b.last_name or "").split()]
    letters = [w for part in parts for w in part]
    if (len(letters) < 6 or not all(len(w) == 1 and w.isalpha() for w in letters)
            or max(len(part) for part in parts) < 3):
        return
    longest = max(parts, key=len)
    if not re.search(r"(?i)(?<![\w])" + r"[ \t]+".join(map(re.escape, longest)) + r"(?![\w])", text):
        return

    def joined(part: list[str]) -> str | None:
        word = "".join(part)
        return (word.capitalize() if word.isupper() or word.islower() else word) or None

    b.first_name, b.middle_name, b.last_name = (joined(part) for part in parts)


def _ground_name(profile: BONCProfileExtraction, text: str) -> None:
    b = profile.basic_details
    if not b.first_name or " " in b.first_name.strip():
        return
    words = _find_name_line(text, b.first_name, b.last_name)
    if not words:
        return
    lowered = [w.lower().rstrip(".") for w in words]
    # Only correct a split the line can explain: the model's last/middle name must be in it
    # (a middle initial such as "A" counts for "Anand").
    if b.last_name and any(p.lower() not in lowered for p in b.last_name.split()):
        return
    # With the last name confirmed by the heading line, the line is the full name: a middle
    # name it lacks came from elsewhere (an email "himani_jha@..." gave "Jha").
    if b.middle_name and not b.last_name:
        for p in b.middle_name.split():
            p = p.lower().rstrip(".")
            if not p or not any(w == p or (len(p) == 1 and w.startswith(p)) for w in lowered[1:]):
                return
    b.first_name = _display_case(words[0])
    b.last_name = _display_case(words[-1])
    b.middle_name = " ".join(_display_case(w) for w in words[1:-1]) or None


# ---------------------------------------------------------------------------
# Social links
# ---------------------------------------------------------------------------
def _parses_as_url(url: str) -> bool:
    """False for text urlparse rejects, e.g. a template's "[Add Link]" ("https://[Add Link]")."""
    try:
        urlparse(url if "://" in url else f"https://{url}")
    except ValueError:
        return False
    return True


def _link_key(url: str) -> str:
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return f"{host}{parsed.path.rstrip('/')}".lower()


def _is_real_host(url: str) -> bool:
    host = urlparse(url if "://" in url else f"https://{url}").hostname or ""
    labels = host.split(".")
    return len(labels) >= 2 and all(labels) and re.fullmatch(r"[a-z]{2,}", labels[-1].lower()) is not None


def _urls_in_text(text: str) -> list[str]:
    found: list[tuple[int, str]] = []
    for m in _SCHEME_URL_RE.finditer(text):
        found.append((m.start(), m.group(0)))
    for m in _BARE_PROFILE_RE.finditer(text):
        found.append((m.start(), f"https://{m.group(0)}"))
    out: list[str] = []
    seen: set[str] = set()
    for _, url in sorted(found):
        url = url.rstrip(".:")
        if not _parses_as_url(url):
            continue
        key = _link_key(url)
        if _is_real_host(url) and key not in seen:
            seen.add(key)
            out.append(url)
    return out


def _ground_links(profile: BONCProfileExtraction, text: str) -> None:
    # A placeholder the model copied as a link ("[Add Link]") is no link, and urlparse rejects it.
    profile.networking.social_links = [l for l in profile.networking.social_links if _parses_as_url(l.url)]
    text_urls = _urls_in_text(text)
    by_key = {_link_key(u): u for u in text_urls}
    squashed_text = _squash(text)
    links: list[SocialLink] = []
    seen: set[str] = set()

    model_keys = {_link_key(link.url) for link in profile.networking.social_links}
    for link in profile.networking.social_links:
        url = link.url
        if "@" in urlparse(url if "://" in url else f"https://{url}").netloc:
            continue  # an email address the model wrote as a link ("https://name@example.com")
        host = _link_key(url).split("/")[0]
        if _is_real_host(url) and _link_key(url) not in by_key:
            # Not in the resume (often a misspelt path): take the resume's link on the same site.
            same_site = [u for k, u in by_key.items() if k.split("/")[0] == host and k not in model_keys]
            if len(same_site) == 1:
                url = same_site[0]
        if not _is_real_host(url):
            # e.g. "https://.../rohank-example": recover the real URL by its path, else drop it.
            tail = urlparse(url if "://" in url else f"https://{url}").path.rstrip("/").lower()
            match = next((u for u in text_urls if tail and _link_key(u).endswith(tail)), None)
            if match is None:
                continue
            url = match
        elif _link_key(url) in by_key:
            url = by_key[_link_key(url)]  # the resume's exact spelling
        elif _squash(_link_key(url)) not in squashed_text:
            # Invented from the name ("linkedin.com/in/<first>-<last>", "<name>.com") when the
            # resume only has an email address: never fill a link the resume does not contain.
            continue
        key = _link_key(url)
        if "/" not in key and any(host == d or host.endswith("." + d) for d in _PROFILE_DOMAINS):
            continue  # bare template icon link like "https://linkedin.com/" is not a profile
        if key in seen:
            continue
        seen.add(key)
        links.append(SocialLink(platform=link.platform, url=url))

    for url in text_urls:
        key = _link_key(url)
        host = key.split("/")[0]
        if key in seen or not any(host == d or host.endswith("." + d) for d in _PROFILE_DOMAINS):
            continue
        if "/" not in key:  # bare domain such as "linkedin.com" is not a profile
            continue
        seen.add(key)
        links.append(SocialLink(platform=platform_from_url(url) or "Website", url=url))

    profile.networking.social_links = _one_link_per_profile(links)[:_MAX_SOCIAL_LINKS]


def _one_link_per_profile(links: list[SocialLink]) -> list[SocialLink]:
    """A profile site's links of one account count once: "github.com/rudra-clrscr/VoiceNemo" (a
    project) is not another social link next to "github.com/rudra-clrscr". The shortest link of
    the account stays, in the place of its first one."""
    def account(link: SocialLink) -> str | None:
        key = _link_key(link.url)
        host, _, path = key.partition("/")
        if not path or not any(host == d or host.endswith("." + d) for d in _PROFILE_DOMAINS):
            return None
        depth = 2 if host.endswith("linkedin.com") else 1  # "in/<name>"; elsewhere "<name>"
        return host + "/" + "/".join(path.split("/")[:depth])

    best: dict[str, SocialLink] = {}
    for link in links:
        acc = account(link)
        if acc is not None and (acc not in best or len(_link_key(link.url)) < len(_link_key(best[acc].url))):
            best[acc] = link
    out, placed = [], set()
    for link in links:
        acc = account(link)
        if acc is None:
            out.append(link)
        elif acc not in placed:
            placed.add(acc)
            out.append(best[acc])
    return out


# ---------------------------------------------------------------------------
# Ongoing roles / studies
# ---------------------------------------------------------------------------
def _entry_window(text_lower: str, name: str, other_names: list[str], size: int = _ENTRY_WINDOW_CHARS) -> str | None:
    start = text_lower.find(name.lower())
    if start < 0:
        return None
    end = min(len(text_lower), start + len(name) + size)
    for other in other_names:
        pos = text_lower.find(other.lower(), start + len(name))
        if 0 <= pos < end:
            end = pos
    return text_lower[start:end]


def _ground_ongoing(items: list, name_attr: str, flag_attr: str, text: str, all_names: list[str]) -> None:
    """Flag entries whose own date range (the first one after the entry's name) ends in "Present"."""
    text_lower = text.lower()
    for item in items:
        name = getattr(item, name_attr)
        if not name or item.to_date or getattr(item, flag_attr):
            continue
        window = _entry_window(text_lower, name, [n for n in all_names if n.lower() != name.lower()])
        first_range = _DATE_RANGE_RE.search(window) if window else None
        if first_range and first_range.group(1).lower() in _ONGOING_ENDS:
            setattr(item, flag_attr, True)


_STILL_STUDYING_RE = re.compile(
    r"\b(?:present|current(?:ly)?|pursuing|ongoing|expected|anticipated|appearing|in\s+progress|till\s+date|to\s+date|now)\b",
    re.IGNORECASE,
)


def _fix_false_studying(profile: BONCProfileExtraction, text: str, all_names: list[str]) -> None:
    """The model writes "Present" for a finished degree ("Swami Vivekananda Institute ... 2017").
    A school stays "currently studying" only when its part of the resume (the two lines above
    its name, through to the next entry) says so, or shows a year still to come. An entry
    without a school is looked up by its degree."""
    lines = text.lower().splitlines()
    this_year = date.today().year
    for edu in profile.education_and_experience.education:
        name = (edu.institute_name or edu.degree or "").lower()
        if not edu.currently_studying_here or len(name) < 4:
            continue
        at = next((i for i, ln in enumerate(lines) if name in ln), None)
        window = _entry_window(text.lower(), name, [n for n in all_names if n.lower() != name])
        if at is None or window is None:
            continue
        nearby = "\n".join([*lines[max(0, at - 2):at], window, edu.degree or "", edu.field_of_study or ""])
        future = any(int(y) > this_year for y in re.findall(r"\b(?:19|20)\d{2}\b", window))
        if not (_STILL_STUDYING_RE.search(nearby) or future):
            edu.currently_studying_here = False


# ---------------------------------------------------------------------------
# Skills, tools, languages, certifications: keep only what the resume mentions
# ---------------------------------------------------------------------------
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_PROGRAMMING_LANGUAGES = {
    "python", "java", "javascript", "typescript", "c", "c++", "c#", "go", "golang", "rust", "ruby", "php",
    "kotlin", "swift", "scala", "sql", "r", "perl", "dart", "html", "css", "bash", "matlab",
    "vb", "vba", "visual basic", "assembly", "cobol", "fortran", "lua", "haskell", "elixir", "erlang",
    "objective-c", "powershell", "groovy", "julia", "solidity", "plsql", "pl/sql", "tsql", "t-sql",
}


def _is_spoken_language(name: str) -> bool:
    """Spoken language names are words: "VB.NET", "HTML5", "C#" and "C++" are programming
    languages, which a resume's "Languages:" line often lists."""
    s = name.strip().lower()
    return bool(s) and s not in _PROGRAMMING_LANGUAGES and re.fullmatch(r"[^\W\d_]+(?:[\s'()-]+[^\W\d_]+)*\)?", s) is not None


def _squash(text: str) -> str:
    return _NON_ALNUM_RE.sub("", text.lower())


def _mentioned(name: str, squashed_text: str) -> bool:
    key = _squash(name)
    if len(key) < 3:  # "C", "R", "Go": too short to check reliably, keep
        return True
    if key in squashed_text:
        return True
    words = [w for w in _NON_ALNUM_RE.split(name.lower()) if len(w) >= 4]
    return bool(words) and sum(w in squashed_text for w in words) * 2 >= len(words)


_RUN_ON_MIN_WORDS = 6


def _listed(name: str, squashed_text: str, text_lower: str) -> bool:
    """A skill or tool the resume really names. Besides ``_mentioned``: no letters the resume never
    uses (a small model can end a list item in another script: "Pre-S售"), and no run-on item, where
    the model wrote several neighbouring items as one ("TIBCO Spotfire Hyperion ITSoft Target
    Operating Model"): enough of its words occur in the resume, but not the item itself."""
    if any(ch.isalpha() and not ch.isascii() and ch.lower() not in text_lower for ch in name):
        return False
    if not _mentioned(name, squashed_text):
        return False
    words = [w for w in _NON_ALNUM_RE.split(name.lower()) if w]
    if len(words) < _RUN_ON_MIN_WORDS:
        return True
    pattern = r"(?<![a-z0-9])" + r"\s+".join(map(re.escape, name.lower().split())) + r"(?![a-z0-9])"
    return re.search(pattern, text_lower) is not None


_NO_EXPIRY_RE = re.compile(r"\b(?:no expiry|no expiration|does not expire|never expires|lifetime|non-expiring)\b", re.IGNORECASE)


def _merge_split_names(names: list[str], text_lower: str) -> list[str]:
    """Rejoin a term the model split in two ("Agentic AI" + "Workflows") when the resume
    writes it as one phrase. Neighbours split by a comma stay apart, and so do one-per-line
    lists; a line break only counts as a space inside a wrapped comma-separated line."""
    out: list[str] = []
    for name in names:
        if out:
            joined = f"{out[-1]} {name}"
            # One way to match each gap: "[ \t]*\n?[ \t]*" let a long run of spaces (PDF tables) split
            # between its two halves in every way, and a failed match tried them all (it froze the app).
            pattern = r"(?<![a-z0-9])" + r"[ \t]*(?:\n[ \t]*)?".join(map(re.escape, joined.lower().split())) + r"(?![a-z0-9])"
            for m in re.finditer(pattern, text_lower):
                if ("\n" not in m.group(0) or _is_wrapped_list_line(text_lower, m.start())
                        or _is_wrapped_bullet(text_lower, m)):
                    out[-1] = joined
                    break
            else:
                out.append(name)
            continue
        out.append(name)
    return out


_WRAPPED_LINE_MIN_CHARS = 60  # a line only wraps once it reaches the page width


def _is_wrapped_list_line(text: str, pos: int) -> bool:
    line_start = text.rfind("\n", 0, pos) + 1
    line = text[line_start: text.find("\n", pos)].rstrip()
    return ", " in line and not line.endswith(",") and len(line) >= _WRAPPED_LINE_MIN_CHARS


_BULLET_START_RE = re.compile(r"^\s*[•\-*–·▪●◦➢►✓]")


def _is_wrapped_bullet(text: str, m: re.Match) -> bool:
    """The match runs from a bullet line onto the next line, which has no bullet of its own and
    ends where the match ends: one bulleted item wrapped at the page (or table cell) edge."""
    nl = m.start() + m.group(0).index("\n")
    prev_line = text[text.rfind("\n", 0, m.start()) + 1: nl]
    line_end = text.find("\n", nl + 1)
    next_line = text[nl + 1: line_end if line_end >= 0 else len(text)]
    return (bool(_BULLET_START_RE.match(prev_line)) and not _BULLET_START_RE.match(next_line)
            and not next_line[m.end() - nl - 1:].strip())


def _first_of_squeezed_list(name: str) -> str:
    """At the list's item cap a small model writes the rest of the list into the last item
    ('Entity Framework","Dapper","LINQ'): keep the first name only."""
    return re.split(r'"\s*,\s*"|",|,"', name)[0].strip(' "') if '"' in name else name


def _merge_split_skills(profile: BONCProfileExtraction, text_lower: str) -> None:
    skills = profile.education_and_experience.skills
    for s in [*skills.primary, *skills.secondary]:
        s.name = _first_of_squeezed_list(s.name)
    ee = profile.education_and_experience
    ee.tools = [_first_of_squeezed_list(t) for t in ee.tools]
    tiers = [(s, "primary") for s in skills.primary] + [(s, "secondary") for s in skills.secondary]
    merged = _merge_split_names([s.name for s, _ in tiers], text_lower)
    if len(merged) == len(tiers):
        return
    by_name = {s.name: (s, tier) for s, tier in tiers}
    primary, secondary = [], []
    for name in merged:
        original = by_name.get(name)
        if original is None:  # a joined name: keep the first part's rating and tier
            first = next(s for s, _ in tiers if name.startswith(s.name + " "))
            original = (first.model_copy(update={"name": name}), by_name[first.name][1])
        (primary if original[1] == "primary" else secondary).append(original[0])
    skills.primary, skills.secondary = primary, secondary


_PAREN_RE = re.compile(r"\(([^()]*)\)")


def _cert_lines(cert, text: str) -> str | None:
    """The certificate's line in the resume, plus the next one only when the name wrapped onto it
    (the next line is usually another certificate, with its own date)."""
    lines = text.splitlines()
    low = [ln.lower() for ln in lines]
    name, issuer = (cert.name or "").lower(), (cert.issuer or "").lower()
    # Name and issuer together first: a short name ("Python") also appears in the skills list.
    tests = []
    if name and issuer:
        tests.append(lambda ln: name in ln and issuer in ln)
    if len(name) >= 4:
        tests.append(lambda ln: name in ln)
    if len(issuer) >= 4:
        tests.append(lambda ln: issuer in ln)
    for test in tests:
        for i, ln in enumerate(low):
            if test(ln):
                return lines[i] if name in ln else " ".join(lines[i: i + 2])
    return None


def _ground_cert_date(cert, text: str) -> None:
    """An issue date needs its year on the certificate's own line: the model copies one
    certificate's date onto the next. A "(Jan 2024 - Mar 2024)" course was issued at its end."""
    own = _cert_lines(cert, text)
    if own is None:
        return
    period = next((p for p in _PAREN_RE.findall(own) if _YEAR_RE.search(p)), None)
    dated = [d.strip() for d in _PERIOD_SPLIT_RE.split(period) if _YEAR_RE.search(d)] if period else []
    if cert.issue_date and not set(_YEAR_RE.findall(cert.issue_date)) & set(_YEAR_RE.findall(own)):
        cert.issue_date = None
    if dated and (not cert.issue_date or (len(dated) >= 2 and _squash(cert.issue_date) == _squash(dated[0]))):
        cert.issue_date = dated[-1]


def _ground_certifications(profile: BONCProfileExtraction, text: str) -> None:
    for cert in profile.education_and_experience.certifications:
        _split_cert_provider(cert)
        # "PMP - Project Management Institute": the issuer belongs in its own field.
        if cert.issuer:
            for sep in (" - ", " – ", " — ", ", "):
                suffix = f"{sep}{cert.issuer}"
                if cert.name.lower().endswith(suffix.lower()) and len(cert.name) > len(suffix):
                    cert.name = cert.name[: -len(suffix)].strip()
        _ground_cert_date(cert, text)
        if cert.does_not_expire or cert.expiry_date:
            continue
        pos = text.lower().find(cert.name.lower())
        if pos >= 0:
            line_end = text.find("\n", pos)
            if _NO_EXPIRY_RE.search(text[pos: line_end if line_end >= 0 else len(text)]):
                cert.does_not_expire = True


def _ground_lists(profile: BONCProfileExtraction, text: str) -> None:
    squashed = _squash(text)
    _merge_split_skills(profile, text.lower())
    _ground_certifications(profile, text)
    ee = profile.education_and_experience
    text_lower = text.lower()
    ee.tools = [t for t in ee.tools if _listed(t, squashed, text_lower)]
    # Each item once (the prompt asks for it): software the model also put under tools stays a tool.
    tool_keys = {_squash(t) for t in ee.tools}
    before = len(ee.skills.primary) + len(ee.skills.secondary)
    ee.skills.primary = [s for s in ee.skills.primary if _listed(s.name, squashed, text_lower) and _squash(s.name) not in tool_keys]
    ee.skills.secondary = [s for s in ee.skills.secondary if _listed(s.name, squashed, text_lower) and _squash(s.name) not in tool_keys]
    # Dropped primary skills leave room: promote from secondary to keep the top five full.
    while len(ee.skills.primary) < 5 and ee.skills.secondary:
        ee.skills.primary.append(ee.skills.secondary.pop(0))
    ee.languages = [
        lang for lang in ee.languages
        if _is_spoken_language(lang.language) and _mentioned(lang.language, squashed)
        # a whole word: "German" is not in "Munich, Germany"
        and (len(lang.language) < 3 or re.search(rf"\b{re.escape(lang.language)}\b", text, re.IGNORECASE))
    ]
    ee.certifications = [c for c in ee.certifications if _mentioned(c.name, squashed)]
    prefs = profile.career_preferences
    prefs.target_roles = [r for r in prefs.target_roles if _mentioned(r, squashed)]
    prefs.preferred_locations = [loc for loc in prefs.preferred_locations if _mentioned(loc, squashed)]
    ee.sub_domains = [d for d in ee.sub_domains if _mentioned(d, squashed)]
    dropped = before - len(ee.skills.primary) - len(ee.skills.secondary)
    _fill_from_sections(profile, text, dropped)
    _move_tools_out_of_skills(profile)
    _ground_domains(profile)


# ---------------------------------------------------------------------------
# Fallback: read skills, tools and spoken languages from the resume's own sections
# ---------------------------------------------------------------------------
# The model sometimes skips these lists (long resumes, or it invents its own keys). The
# resume's "Technical Skills" / "Languages Known" sections hold them in a predictable form.
_LIST_BULLET_RE = re.compile(r"^\s*#*\s*(?:[•\-*–·▪●◦➢►✓]+|o(?=\s))?\s*")  # "## " from OCR markdown
_SKILLS_HEAD_RE = re.compile(
    r"\b(?:skills?|skill\s*set|competenc(?:y|ies)|capabilit(?:y|ies)|expertise|tech(?:nical)?\s+stack|technologies)\b",
    re.IGNORECASE,
)
_LANG_HEAD_RE = re.compile(r"^(?:languages?\s+known|known\s+languages|spoken\s+languages|languages?)\b", re.IGNORECASE)
_OTHER_HEAD_RE = re.compile(
    r"^(?:work\s+)?(?:experience|employment|education|academics?|projects?|certifications?|certificates?|achievements?"
    r"|awards?|hobbies|interests|personal|declaration|summary|profile|objective|publications?|references?"
    r"|internships?|training|activities|strengths|contact|career)\b",
    re.IGNORECASE,
)
_TOOL_LABEL_RE = re.compile(
    r"tool|framework|technolog|platform|database|\bdb\b|software|\bide\b|cloud|devops|librar|server|operating|\bos\b",
    re.IGNORECASE,
)
_DOMAIN_LABEL_RE = re.compile(r"domain|industr|sector", re.IGNORECASE)
_BARE_LABEL_RE = re.compile(
    r"^(?:languages?|tools?|databases?|frameworks?|technologies|cloud|platforms?|libraries|devops|ides?)\s+(?=\S)",
    re.IGNORECASE,
)
_ITEM_SPLIT_RE = re.compile(r"\s*(?:[,;|]|\s•\s|\s/\s)\s*")
_DATE_LIKE_RE = re.compile(r"\b(?:19|20)\d{2}\b|\b\d{1,2}/\d{2,4}\b")
_SECTION_MAX_LINES = 20
_HEAD_MAX_WORDS = 4
_ITEM_MAX_CHARS = 40
_ITEM_MAX_WORDS = 4
_ACTION_VERBS = {
    "delivered", "resolved", "created", "developed", "built", "designed", "implemented", "managed", "led", "worked",
    "improved", "reduced", "increased", "collaborated", "maintained", "provided", "integrated", "optimized",
    "handled", "responsible", "performed", "achieved", "ensured", "supported", "using", "used",
}
_SPOKEN_LANGUAGES = {
    "english", "hindi", "bengali", "bangla", "marathi", "tamil", "telugu", "kannada", "malayalam", "gujarati",
    "punjabi", "urdu", "odia", "oriya", "assamese", "konkani", "sindhi", "kashmiri", "nepali", "sanskrit",
    "maithili", "bhojpuri", "tulu", "french", "german", "spanish", "italian", "portuguese", "russian", "arabic",
    "persian", "farsi", "japanese", "korean", "chinese", "mandarin", "cantonese", "dutch", "swedish", "turkish",
    "thai", "vietnamese", "indonesian", "malay", "sinhala", "hebrew", "greek", "polish",
}
_LANG_ITEM_RE = re.compile(r"^([A-Za-z]+)\s*(?:[(\-–—:]\s*([A-Za-z /]+?)\s*\)?)?$")


def _is_heading(line: str) -> bool:
    return len(line) <= 40 and "," not in line and bool(_OTHER_HEAD_RE.match(line) or _LANG_HEAD_RE.match(line))


def _ends_section(line: str) -> bool:
    """A new heading, an all-caps title ("PROFESSIONAL EXPERIENCE") or a dated line."""
    letters = [c for c in line if c.isalpha()]
    all_caps = len(letters) >= 4 and line.upper() == line and "," not in line and len(line) <= 40
    return _is_heading(line) or all_caps or bool(_DATE_LIKE_RE.search(line))


def _split_items(values: str, strict: bool = False) -> list[str]:
    """Split a comma list into short items. ``strict`` (unlabelled lines) rejects the whole
    line when it reads like a sentence that merely contains commas."""
    raw_items = [re.sub(r"^(?:and|&)\s+", "", r.strip().rstrip(".")).strip() for r in _split_outside_brackets(values)]
    raw_items = [r for r in raw_items if r]
    if strict and (values.rstrip().endswith(".") or any(len(r.split()) > _ITEM_MAX_WORDS for r in raw_items)):
        return []
    out = []
    for item in raw_items:
        if not (2 <= len(item) <= _ITEM_MAX_CHARS and len(item.split()) <= _ITEM_MAX_WORDS):
            continue
        if not item[0].isalnum() or item.endswith(":") or _DATE_LIKE_RE.search(item) or not re.search(r"[A-Za-z]", item):
            continue
        if re.search(r"\s[—–]\s", item) or item.split()[0].lower() in _ACTION_VERBS:  # "Course — Coursera", "Delivered secure"
            continue
        if item == item.lower() and item[0].isalpha():  # "fixed bugs", "and": prose, not a skill name
            continue
        out.append(item)
    return out


def _split_outside_brackets(values: str) -> list[str]:
    """Split on list separators, but keep "LLM APIs (OpenAI, LangChain)" in one piece."""
    parts, depth, start = [], 0, 0
    for m in re.finditer(r"[()]|" + _ITEM_SPLIT_RE.pattern, values):
        tok = m.group(0)
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            parts.append(values[start:m.start()])
            start = m.end()
    parts.append(values[start:])
    return [x for x in parts if x.strip()]


def _is_sub_label(lines: list[str], k: int) -> bool:
    """A short title-case label alone on its line ("Frameworks", "Languages & Data") whose
    comma list starts on the next line. A real "Languages" section (English, Hindi) is not one."""
    line = lines[k]
    if (not line or "," in line or ":" in line or len(line) > 40 or len(line.split()) > _HEAD_MAX_WORDS
            or line.upper() == line or _DATE_LIKE_RE.search(line) or _OTHER_HEAD_RE.match(line)):
        return False
    nxt = next((ln for ln in lines[k + 1: k + 3] if ln), "")
    if "," not in nxt or ":" in nxt:
        return False
    return not any(w.lower() in _SPOKEN_LANGUAGES for w in re.findall(r"[A-Za-z]+", nxt))


def _is_skills_heading(label: str) -> bool:
    return (
        len(label.split()) <= _HEAD_MAX_WORDS and "," not in label and not re.search(r"\s[—–-]\s", label)
        and bool(_SKILLS_HEAD_RE.search(label)) and not _OTHER_HEAD_RE.match(label)
    )


def _section_lists(text: str) -> tuple[list[str], list[str], list[str]]:
    """Skills, tools and domains listed under skills-type headings. Labelled lines like
    "Developer Tools: Git, IIS" go to tools, "Domains: ..." to domains, others to skills."""
    found: dict[str, list[str]] = {"skills": [], "tools": [], "domains": []}

    def route(label: str, default: str) -> str:
        if _DOMAIN_LABEL_RE.search(label):
            return "domains"
        if _TOOL_LABEL_RE.search(label) and not re.search(r"skill", label, re.IGNORECASE):
            return "tools"
        return default

    raw_lines = text.splitlines()
    lines = [_LIST_BULLET_RE.sub("", ln).strip() for ln in raw_lines]
    # A bulleted line is an item, never a label for the next line ("• Target Operating Model (TOM)"
    # above "• Pre-Sales, Farming & GTM Strategy" in a capability table).
    bulleted = [bool(_BULLET_START_RE.match(ln)) for ln in raw_lines]
    i = 0
    while i < len(lines):
        head = lines[i]
        label, _, inline = head.partition(":")
        if not _is_skills_heading(label):
            i += 1
            continue
        target = route(label, "skills")
        j = i + 1
        if inline.strip():
            # "Technologies: Java, Spring" (often inside a project): just that line and its wrap.
            body = [head]
            while j < len(lines) and body[-1].rstrip().endswith(","):
                body.append(lines[j])
                j += 1
        else:
            body, filled = [], 0
            while j < len(lines) and filled < _SECTION_MAX_LINES and (
                (not bulleted[j] and _is_sub_label(lines, j)) or not _ends_section(lines[j])
            ):
                body.append(lines[j])
                filled += bool(lines[j])
                j += 1
        current, continues, labelled = target, False, False
        body_bulleted = bulleted[j - len(body): j]
        for k, line in enumerate(body):
            if not line:
                continues = labelled = False
                continue
            if not body_bulleted[k] and _is_sub_label(body, k):  # "Frameworks" on its own line, its list on the next
                target = current = route(line, "skills")
                labelled = True
                continue
            sub_label, sep, values = line.partition(":")
            if sep and len(sub_label) <= 40 and "," not in sub_label:
                current = route(sub_label, "skills")
                if not values.strip():  # "Domains:" with its values on the following lines
                    target = current
                items = _split_items(values)
            elif continues or labelled:
                items = _split_items(line)
            else:
                bare = _BARE_LABEL_RE.match(line)  # "Tools Git, TFS": a label that lost its colon
                if bare:
                    current = route(bare.group(0), "skills")
                    items = _split_items(line[bare.end():])
                else:
                    current = target
                    short = len(line.split()) <= _ITEM_MAX_WORDS or (body_bulleted[k] and len(line) <= _ITEM_MAX_CHARS)
                    items = _split_items(line, strict=True) if ("," in line or short) else []
            found[current].extend(items)
            continues = line.rstrip().endswith(",")
        i = j
    return found["skills"], found["tools"], found["domains"]


def _section_languages(text: str) -> list[dict[str, str | None]]:
    found: dict[str, dict[str, str | None]] = {}
    lines = [_LIST_BULLET_RE.sub("", ln).strip() for ln in text.splitlines()]
    for i, line in enumerate(lines):
        m = _LANG_HEAD_RE.match(line)
        if not m or len(m.group(0)) > 30:
            continue
        rest = line[m.end():].lstrip(" :-–")
        body = ([rest] if rest else []) + lines[i + 1: i + 7]
        for chunk in body:
            if not rest and _is_heading(chunk):
                break
            for item in re.split(r"\s*(?:[,;|/]|\band\b)\s*", chunk):
                lm = _LANG_ITEM_RE.match(item.strip())
                if lm and lm.group(1).lower() in _SPOKEN_LANGUAGES:
                    found.setdefault(lm.group(1).lower(), {"language": lm.group(1).title(), "proficiency": lm.group(2)})
            if rest:  # an inline list ends on its own line
                break
    return list(found.values())


def _profile_names(profile: BONCProfileExtraction) -> tuple[set[str], set[str]]:
    """Organisation names, and title/place names, from the rest of the profile. A two-column
    layout can interleave them with the skills list, and they are never skills."""
    ee, b = profile.education_and_experience, profile.basic_details
    orgs = {_squash(n) for n in [e.company_name for e in ee.experience] + [e.institute_name for e in ee.education] if n}
    others = [e.designation for e in ee.experience] + [e.degree for e in ee.education]
    places = [e.location for e in ee.experience + ee.education]
    places += [b.primary_address.city, b.primary_address.state, b.primary_address.country, profile.networking.location]
    exact = {_squash(n) for n in others if n} | {_squash(part) for p in places if p for part in p.split(",")}
    return {o for o in orgs if len(o) >= 5}, exact - {""}


_SPARSE_SKILLS = 5


def _fill_from_sections(profile: BONCProfileExtraction, text: str, dropped: int = 0) -> None:
    """``dropped``: model skills grounding removed (invented, run-on, or also under tools)."""
    ee = profile.education_and_experience
    orgs, exact = _profile_names(profile)

    def keep(item: str) -> bool:
        key = _squash(item)
        return key not in exact and not any(o in key for o in orgs)

    skills, tools, domains = ([x for x in found if keep(x)] for found in _section_lists(text))
    current = ee.skills.primary + ee.skills.secondary
    sparse = len(current) < _SPARSE_SKILLS
    # The model returned few skills, or grounding dropped some of its items: top up from the resume's
    # own skills section, in its order, after the model's own ranking. A full, clean list stays as is.
    room = min(MAX_PRIMARY_SKILLS + AUTOFILL_MAX_SECONDARY_SKILLS - len(current), 99 if sparse else dropped)
    if room > 0 and skills:
        have = [_squash(s.name) for s in current]
        tool_keys = {_squash(t) for t in ee.tools}
        # Skip pieces of a skill already listed ("Agentic AI" of a wrapped "Agentic AI Workflows"),
        # and the items already under tools.
        extra = [x for x in skills if not any(_squash(x) in h for h in have) and _squash(x) not in tool_keys
                 and _squash(re.sub(r"\s*\([^)]*\)$", "", x)) not in have  # "Global Program Management (PMO)"
                 and x.split()[0].lower() not in _SPOKEN_LANGUAGES]  # "English (fluent)" of a languages line
        if not sparse or ee.tools:  # software ("SAP R/3", "Oracle GFS") stays out when tools has a list
            extra = [x for x in extra if not _is_tool(x) and not _is_tool(x.split()[0])]
        ee.skills = Skills.model_validate([s.model_dump() for s in current] + _dedupe(extra)[:room])
    taken = {_squash(s.name) for s in ee.skills.primary + ee.skills.secondary}
    if not ee.tools and tools:
        ee.tools = _dedupe([t for t in tools if _squash(t) not in taken])[:30]
    if not ee.sub_domains and domains:
        ee.sub_domains = _dedupe(domains)[:10]
    if not ee.languages:
        ee.languages = [LanguageItem.model_validate(item) for item in _section_languages(text)][:10]


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    return [x for x in items if not (_squash(x) in seen or seen.add(_squash(x)))]


# Frameworks, software, platforms and methodologies: these belong under Tools, not Skills.
_TOOL_KEYS = {
    # frameworks and libraries
    "net", "netcore", "netframework", "aspnet", "aspnetmvc", "aspnetcore", "aspnetcoremvc", "aspnetwebapi",
    "aspnetwebforms", "netcoreapi", "adonet", "entityframework", "entityframeworkcore",
    "webapi", "jquery", "react", "reactjs", "reactnative", "angular", "angularjs", "vue", "vuejs", "nextjs",
    "nodejs", "expressjs", "django", "flask", "fastapi", "spring", "springboot", "hibernate", "laravel",
    "rails", "rubyonrails", "bootstrap", "tailwind", "tailwindcss", "redux", "flutter", "tensorflow",
    "pytorch", "keras", "pandas", "numpy", "scikitlearn", "opencv", "langchain", "selenium", "junit", "pytest",
    # software and platforms
    "git", "github", "gitlab", "bitbucket", "jira", "confluence", "docker", "kubernetes", "jenkins",
    "terraform", "ansible", "postman", "swagger", "visualstudio", "vscode", "visualstudiocode", "eclipse",
    "intellij", "androidstudio", "xcode", "excel", "msexcel", "advancedexcel", "msoffice", "microsoftoffice",
    "powerbi", "tableau", "sap", "tally", "tallyerp", "salesforce", "figma", "photoshop", "illustrator",
    "autocad", "solidworks", "catia", "sqlserver", "mssqlserver", "mysql", "postgresql", "postgres",
    "mongodb", "oracle", "firebase", "redis", "elasticsearch", "aws", "azure", "gcp", "googlecloud", "linux",
    "unix", "windowsserver", "iis", "wordpress", "shopify", "unity", "blender", "zoho", "hubspot",
    "sharepoint", "servicenow", "crystalreports", "ssrs", "ssis", "kafka", "rabbitmq", "nginx",
    # methodologies
    "agile", "scrum", "kanban", "sixsigma", "leansixsigma", "itil", "pmp",
}


def _is_tool(name: str) -> bool:
    key = _squash(name)
    return key in _TOOL_KEYS or key.rstrip("0123456789") in _TOOL_KEYS  # "Angular 14", "Tally ERP 9"


def _move_tools_out_of_skills(profile: BONCProfileExtraction) -> None:
    """A resume's single SKILLS list mixes languages with frameworks and software, and the model
    copies it all into skills. When it gave no tools, move the secondary skills that are tools."""
    ee = profile.education_and_experience
    if ee.tools and not (ee.skills.primary or ee.skills.secondary):
        # The opposite slip: a "Tools/Technologies:" list read whole into tools leaves no skills.
        # Languages and anything not a known tool ("C#", "JavaScript") are skills.
        to_skills = [t for t in ee.tools if t.lower() in _PROGRAMMING_LANGUAGES or not _is_tool(t)]
        if to_skills:
            ee.skills = Skills.model_validate(to_skills)
            ee.tools = [t for t in ee.tools if t not in to_skills]
        return
    if ee.tools:
        return
    moved = [s.name for s in ee.skills.secondary if _is_tool(s.name)]
    if moved:
        ee.skills.secondary = [s for s in ee.skills.secondary if not _is_tool(s.name)]
        ee.tools = moved


_SOFTWARE_ROLE_RE = re.compile(
    r"developer|programmer|software|devops|data\s+scien|full[\s-]?stack|front[\s-]?end|back[\s-]?end|\bsde\b|\.net",
    re.IGNORECASE,
)
_MIN_TECH_ITEMS = 3


def _ground_domains(profile: BONCProfileExtraction) -> None:
    """Sub-domains are niches, not a second skills list ("Python", "SQL" are dropped). Long
    resumes can run out of output before the industry; a software role with a technical
    skill set is in Technology & Software."""
    ee = profile.education_and_experience
    skills = ee.skills.primary + ee.skills.secondary
    names = {_squash(s.name) for s in skills} | {_squash(t) for t in ee.tools}
    ee.sub_domains = [
        d for d in ee.sub_domains
        if _squash(d) not in names and not _is_tool(d) and d.lower() not in _PROGRAMMING_LANGUAGES
    ]
    if ee.industry_clusters:
        return
    roles = [e.designation or "" for e in ee.experience] + [profile.networking.profession or ""]
    tech = [n for n in [s.name for s in skills] + ee.tools if _is_tool(n) or n.lower() in _PROGRAMMING_LANGUAGES]
    if any(_SOFTWARE_ROLE_RE.search(r) for r in roles) and len(tech) >= _MIN_TECH_ITEMS:
        ee.industry_clusters = ["Technology & Software"]


# "SSM Learning Centre (Jan 2024 - Mar 2024) - .Net Full Stack Development": provider, period, course.
_CERT_PERIOD_RE = re.compile(r"^(?P<left>[^()]+?)\s*\((?P<period>[^()]*)\)\s*[-–—:]\s*(?P<right>.+)$")
_DURATION_RE = re.compile(r"^\d+\s*(?:days?|weeks?|months?|years?|hours?|hrs?)$", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_PERIOD_SPLIT_RE = re.compile(r"\s*(?:-|–|—|\bto\b)\s*", re.IGNORECASE)
_COURSE_WORD_RE = re.compile(
    r"\b(?:certifi\w*|course|training|program+e?|diploma|bootcamp|workshop|associate|professional|"
    r"practitioner|specialist|developer|architect|engineer|analyst|fundamentals|essentials)\b",
    re.IGNORECASE,
)


def _split_cert_provider(cert) -> None:
    m = _CERT_PERIOD_RE.match(cert.name)
    if not m:
        return
    period = m.group("period").strip()
    dated = [p for p in _PERIOD_SPLIT_RE.split(period) if _YEAR_RE.search(p)]
    if not (dated or _DURATION_RE.match(period)):  # "(During College)" is not a period
        return
    left, right = m.group("left").strip(), m.group("right").strip()
    if cert.issuer:
        # The model may fill the issuer and still leave the whole line in the name.
        issuer = _squash(cert.issuer)
        if _squash(left) == issuer:
            cert.name = right
        elif _squash(right) == issuer:
            cert.name = left
        else:
            return  # a different issuer: leave the model's reading alone
    elif _COURSE_WORD_RE.search(left) and not _COURSE_WORD_RE.search(right):
        cert.name, cert.issuer = left, right  # "AWS Developer Associate (2023) - Amazon"
    else:
        cert.name, cert.issuer = right, left
    if dated and not cert.issue_date:
        cert.issue_date = dated[-1]  # completed at the end of the period


# ---------------------------------------------------------------------------
# Details the model copies from elsewhere in the resume
# ---------------------------------------------------------------------------
_SCHOOL_DEGREE_RE = re.compile(
    r"^(?:10th|12th|10\s*\+\s*2|xii?|ssc|hsc|sslc|hslc|matric\w*|(?:senior\s+|higher\s+)?secondary|"
    r"intermediate|class\s+(?:xii?|1[02]))\b",
    re.IGNORECASE,
)
_LANG_LEVEL_RE = re.compile(
    r"\b(?:native|bilingual|mother\s*tongue|fluent\w*|professional|conversational|elementary|basic|beginner|"
    r"intermediate|advanced|proficient|expert|working|read|write|speak)\b",
    re.IGNORECASE,
)
_EMPLOYMENT_WORDS = (
    ("Internship", re.compile(r"\binternship\b|\bintern\b", re.IGNORECASE)),
    ("Part-time", re.compile(r"\bpart[\s-]?time\b", re.IGNORECASE)),
    ("Contract", re.compile(r"\bcontract(?:ual)?\b", re.IGNORECASE)),
    ("Full-time", re.compile(r"\bfull[\s-]?time\b", re.IGNORECASE)),
)
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)
_CONTEXT_LINES = 3
_PLACE_WORD_RE = re.compile(r"[^a-z]+")


def _own_line(text_lower: str, name: str) -> str | None:
    pos = text_lower.find(name.lower())
    if pos < 0:
        return None
    end = text_lower.find("\n", pos)
    return text_lower[text_lower.rfind("\n", 0, pos) + 1: end if end >= 0 else len(text_lower)]


def _place_words(place: str | None) -> set[str]:
    return {w for w in _PLACE_WORD_RE.split((place or "").lower()) if len(w) >= 3}


def _ground_entry_details(profile: BONCProfileExtraction, text: str, all_names: list[str]) -> None:
    ee = profile.education_and_experience
    text_lower = text.lower()
    lines = text_lower.splitlines()
    addr = profile.basic_details.primary_address
    home = _place_words(addr.city) | _place_words(addr.state) | _place_words(profile.networking.location)

    raw = text.splitlines()

    def context(name: str) -> str:
        """Each line naming the entry plus the few lines under it, up to the next entry or heading
        (a name can also appear in a summary, so every mention counts)."""
        key = name.lower()
        others = [n.lower() for n in all_names if n.lower() != key]
        out: list[str] = []
        for idx in (i for i, ln in enumerate(lines) if key in ln):
            out.append(lines[idx])
            for i in range(idx + 1, min(len(lines), idx + 1 + _CONTEXT_LINES)):
                head = raw[i].strip()
                if key in lines[i] or any(o in lines[i] for o in others) or (
                    head and head.upper() == head and any(c.isalpha() for c in head)
                ):
                    break
                out.append(lines[i])
        return "\n".join(out)

    def home_copy(place: str | None, name: str, ctx: str) -> bool:
        # The candidate's own city given to an entry whose part of the resume never names it
        # (the entry's own name does not count: "Maharashtra Board" is not in Maharashtra's text).
        words = _place_words(place)
        ctx = ctx.replace(name.lower(), " ")
        return bool(words & home) and not any(w in ctx for w in words)

    for edu in ee.education:
        if not edu.institute_name or text_lower.find(edu.institute_name.lower()) < 0:
            continue
        ctx = context(edu.institute_name)
        if home_copy(edu.location, edu.institute_name, ctx):
            edu.location = None
        # "10+2 ... (2004)": a stream belongs to a school entry only if its own line names it.
        if edu.field_of_study and edu.degree and _SCHOOL_DEGREE_RE.match(edu.degree.strip()):
            hits = [i for i, ln in enumerate(lines) if edu.degree.lower() in ln]
            field = _squash(edu.field_of_study)
            if hits and not any(field in _squash(" ".join(lines[i:i + 2])) for i in hits):
                edu.field_of_study = None
        # A lone year is the passing year, not the start.
        if edu.from_date and not edu.to_date and not edu.currently_studying_here and not _DATE_RANGE_RE.search(ctx):
            edu.from_date, edu.to_date = None, edu.from_date

    for exp in ee.experience:
        if not exp.company_name or text_lower.find(exp.company_name.lower()) < 0:
            continue
        ctx = context(exp.company_name)
        line = _own_line(text_lower, exp.company_name) or ""
        if home_copy(exp.location, exp.company_name, ctx):
            exp.location = None
        if not exp.location and _REMOTE_RE.search(line):
            exp.location = "Remote"
        # The role's own words win over the model's default ("Full-time" on an "Intern" role).
        own = f"{line} {exp.designation or ''}"
        stated = next((t for t, rx in _EMPLOYMENT_WORDS if rx.search(own)), None)
        if stated:
            exp.employment_type = stated

    # A proficiency the resume never states is the model's guess: leave it for the user.
    raw_lines = text.splitlines()
    for lang in ee.languages:
        if not lang.proficiency:
            continue
        name_re = re.compile(rf"\b{re.escape(lang.language)}\b", re.IGNORECASE)
        hits = [(i, m) for i, ln in enumerate(raw_lines) for m in name_re.finditer(ln)]
        if hits and not any(_states_level(raw_lines, i, m) for i, m in hits):
            lang.proficiency = None


_LIST_SEP_RE = re.compile(r"[,;|•]")


def _states_level(lines: list[str], i: int, m: re.Match) -> bool:
    """A level in this language's own list item: "English (Fluent)", "Fluent in English", or a
    table row with the level on the next line. "Hindi, English (Fluent)" gives Hindi no level."""
    line = lines[i]
    before = _LIST_SEP_RE.split(line[: m.start()])[-1]
    rest = line[m.end():]
    if not rest.strip():  # the language ends the line: its level may sit on the next one
        rest = lines[i + 1] if i + 1 < len(lines) else ""
    after = _LIST_SEP_RE.split(rest)[0]
    return bool(_LANG_LEVEL_RE.search(before) or _LANG_LEVEL_RE.search(after))


_OUTCOME_WINDOW_CHARS = 1500
_OUTCOME_MIN_WORD_SHARE = 0.7
_BULLET_PREFIX_RE = re.compile(r"^\s*[•\-*–·]+\s*")


def _ground_outcomes(profile: BONCProfileExtraction, text: str, all_names: list[str]) -> None:
    """Keep only achievement bullets written in that role's own part of the resume.

    Small models pad this field with generic lines ("Collaborated with teams to ensure quality")
    and copy bullets from neighbouring roles.
    """
    text_lower = text.lower()
    for item in profile.education_and_experience.experience:
        if not item.key_outcomes:
            continue
        anchor = item.company_name or item.designation
        window = _entry_window(
            text_lower, anchor, [n for n in all_names if n.lower() != anchor.lower()], _OUTCOME_WINDOW_CHARS
        ) if anchor else None
        if not window:
            item.key_outcomes = None
            continue
        squashed = _squash(window)
        kept = []
        for line in item.key_outcomes.splitlines():
            bullet = _BULLET_PREFIX_RE.sub("", line).strip()
            words = [w for w in _NON_ALNUM_RE.split(bullet.lower()) if len(w) >= 4]
            if words and sum(w in squashed for w in words) >= _OUTCOME_MIN_WORD_SHARE * len(words):
                kept.append(f"• {bullet}")
        item.key_outcomes = "\n".join(kept) or None


# ---------------------------------------------------------------------------
# Role text: description and key outcomes read from each role's part of the resume
# ---------------------------------------------------------------------------
# The model is not asked for these: it only ever copied the role's bullets, and those copies
# were ~40% of its output (on CPU, ~35 s per resume). The resume text has them verbatim.
_ROLE_MAX_LINES = 40
_DESCRIPTION_MAX_CHARS = 1000  # UserExperiences.Description is nvarchar(max)
_MAX_OUTCOMES = 3
_HAS_BULLET_RE = re.compile(r"^\s*(?:[•\-*–·▪●◦➢►✓]+|o(?=\s))\s*")
_OUTCOME_VERB_RE = re.compile(
    r"\b(?:increas|reduc|improv|sav|achiev|deliver|optimi[sz]|grew|grow|boost|cut|accelerat|scal|automat|"
    r"launch|won|award|exceed|generat|lower|rais|migrat|led)\w*",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:%|x\b|k\b|\+|cr|lakh|million|mn|users|clients|hours|days)|[₹$€£]\s*\d|\b\d{2,}\b")
_LABEL_ONLY_RE = re.compile(r"^(?:designation|role|position|title|duration|location)\s*[-–:]", re.IGNORECASE)


_FULL_LINE_SHARE = 0.8  # a line this much shorter than the widest one ended its point


def _role_items(lines: list[str]) -> list[str]:
    """Bullets and sentences of a role, with lines that wrapped on the page joined back. A new
    point also starts after a blank line, and where a short line is followed by one starting with
    a capital: bullets whose marks and full stops the PDF lost ("…during system / updates or
    additions / Conducted comprehensive testing…")."""
    width = max((len(r.strip()) for r in lines), default=0)
    items: list[str] = []
    gap, prev_len = False, 0
    for raw in lines:
        line = raw.strip()
        if not line:
            gap = True
            continue
        bullet = bool(_HAS_BULLET_RE.match(line))
        line = _HAS_BULLET_RE.sub("", line).strip()
        if not line:
            continue
        ended = prev_len < _FULL_LINE_SHARE * width and line[0].isupper()
        wrapped = (
            items and not bullet and not gap
            and (line[0].islower() or (not re.search(r"[.!?:]$", items[-1]) and not ended))
        )
        if wrapped:
            items[-1] = f"{items[-1]} {line}"
        else:
            items.append(line)
        gap, prev_len = False, len(raw.strip())
    return items


def _clip(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters at its last sentence end, else at a word, with "…"."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    end = max(head.rfind(". "), head.rfind("; "))
    if end >= limit // 2:
        return head[: end + 1]
    return head[: head.rfind(" ")].rstrip(" ,;:-") + "…" if " " in head else head + "…"


_RESULT_LABEL_RE = re.compile(r"^(?:key\s+)?(?:contributions?|achievements?|accomplishments?|impact|results?)\b", re.IGNORECASE)
_DUTY_LABEL_RE = re.compile(r"^(?:responsibilit\w*|project|client|reporting\s*to|team\s+size|environment|tech\w*)\b", re.IGNORECASE)


def _outcome_score(item: str) -> int:
    """Measured results first ("cut costs 30%"), then result verbs or a "Contribution –" label.
    Duties ("Responsibility –", "Project –") are description, not outcomes."""
    if _DUTY_LABEL_RE.match(item):
        return 0
    dated = _DATE_LIKE_RE.sub("", item)  # "2021" is a date, not a result
    return 2 * bool(_NUMBER_RE.search(dated)) + bool(_OUTCOME_VERB_RE.search(item) or _RESULT_LABEL_RE.match(item))


# The next employer's header: a short line of capitalised words ending in a full date
# ("GLA University 29th Jan 2019", "Chetu India Pvt Ltd June 29 2021").
_EMPLOYER_HEADER_RE = re.compile(
    r"^(?P<name>(?:[A-Z][\w&.'()-]*\s+){1,6})(?P<date>(?:\d{1,2}(?:st|nd|rd|th)?\s+)?"
    r"(?i:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?(?:19|20)\d{2})$"
)
_CLIENT_LABEL_RE = re.compile(r"\bclients?\s*[:\-–]", re.IGNORECASE)


def _replace_clients_with_employers(profile: BONCProfileExtraction, text: str) -> None:
    """A client written as the employer: the company appears in the resume only after a
    "Client :" label ("Client : CINC Systems", under a project). The employer is the header
    above it ("Chetu India Pvt Ltd June 29 2021"), from that date; without one the entry goes."""
    ee = profile.education_and_experience
    lines = text.splitlines()
    kept = []
    for exp in ee.experience:
        name = (exp.company_name or "").lower()
        hits = [i for i, ln in enumerate(lines) if name and name in ln.lower()]
        if not hits or not all(_CLIENT_LABEL_RE.search(lines[i]) for i in hits):
            kept.append(exp)
            continue
        header = next((m for ln in reversed(lines[: hits[0]]) if (m := _EMPLOYER_HEADER_RE.match(ln.strip()))), None)
        employer = header.group("name").strip() if header else None
        if not employer or any(_squash(employer) == _squash(e.company_name or "") for e in ee.experience):
            continue  # no employer found, or it is already listed
        exp.company_name, exp.from_date, exp.to_date = employer, header.group("date"), None
        if exp.designation and re.match(r"\s*clients?\b", exp.designation, re.IGNORECASE):
            exp.designation = None  # "Client (HOAst-REAL Project)" is not a job title
        kept.append(exp)
    ee.experience = kept


def _page_footer_re(profile: BONCProfileExtraction) -> re.Pattern[str] | None:
    """The candidate's name with a page number ("Ajay Kuiry 1"), printed at the foot of each page."""
    b = profile.basic_details
    parts = [p for p in (b.first_name, b.last_name) if p]
    if not parts:
        return None
    return re.compile(r"^\s*" + r"\s+".join(map(re.escape, parts)) + r"\s*(?:\d{1,2}|page\s*\d+.*)?\s*$", re.IGNORECASE)


_MONTH_NAME = (
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?"
)
_DATE_LINE_PARTS_RE = re.compile(
    rf"{_MONTH_NAME}|(?:19|20)\d{{2}}|\b\d{{1,2}}\b|\b(?:present|current|now|till|to|until|date|ongoing|today)\b"
    r"|[\s'’`.,/|()–—-]",
    re.IGNORECASE,
)
_HEADER_MAX_LINES = 2
_HEADER_MAX_WORDS = 8


_ONE_DATE = rf"(?:{_MONTH_NAME}[\s,'’]*(?:19|20)?\d{{2}}|\d{{1,2}}[/.-](?:19|20)\d{{2}}|(?:19|20)\d{{2}})"
# An entry's header ending in its date range: "Management Executive (Contractual) | Jun 2022 – Dec 2022".
_RANGE_AT_END_RE = re.compile(
    rf"{_ONE_DATE}\s*(?:-|–|—|\bto\b|\btill\b|\buntil\b)\s*"
    rf"(?:{_ONE_DATE}|present|current(?:ly)?|now|today|ongoing|till\s+date|to\s+date|date)\s*\)?\s*$",
    re.IGNORECASE,
)
_HEADER_MAX_CHARS = 160


def _is_date_line(line: str) -> bool:
    """A line holding only a date or a date range ("Nov'2020 - Mar'2024", "Jan 2021 – Present")."""
    return bool(_YEAR_RE.search(line)) and not _DATE_LINE_PARTS_RE.sub("", line)


_RANGE_AT_START_RE = re.compile(
    rf"^{_ONE_DATE}\s*(?:-|–|—|\bto\b|\btill\b)\s*"
    rf"(?:{_ONE_DATE}|present|current(?:ly)?|now|today|ongoing|till\s+date|to\s+date)\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_PLACE_AFTER_DATES_MAX_WORDS = 5
_SENTENCE_MIN_CHARS = 40  # a role's own text, not a side-column item or a header piece
# Headings of a resume's side column, read in between a role's header and its bullets.
_SIDE_HEAD_RE = re.compile(
    r"^(?:(?:technical|key|core|soft|it)\s+)?(?:skills?|certifications?|certificates?|languages?|interests|hobbies|"
    r"tools?|contact|strengths|awards?|expertise|competenc(?:y|ies))\b\s*:?$",
    re.IGNORECASE,
)
_SUBLABEL_RE = re.compile(r"^projects?\s*:?$", re.IGNORECASE)  # "Project" under a job, before its text
# "Project Name : E-Gov", "Team Size - 5": a field of the role, not a section heading.
_LABEL_VALUE_RE = re.compile(r"^[A-Za-z][\w /&().]{0,30}?\s*[:–-]\s*\S")


def _is_dated_header(line: str) -> bool:
    """An entry's dates, alone, at the end of its title line ("Founder | Jun 2023 – till date"),
    or first with its place after them ("2021 - current Alpharetta, GA"): not a bullet and not a
    sentence."""
    s = line.strip()
    if _is_date_line(s):
        return True
    m = _RANGE_AT_START_RE.match(s)
    if m and not s.endswith(".") and len(m.group("rest").split()) <= _PLACE_AFTER_DATES_MAX_WORDS:
        return True
    return (
        0 < len(s) <= _HEADER_MAX_CHARS
        and not _HAS_BULLET_RE.match(s)
        and not s.endswith(".")
        and bool(_RANGE_AT_END_RE.search(s))
    )


_PLACE_AFTER_RE = re.compile(
    r"^\s*(?:\(\s*(?P<paren>[^()]+?)\s*\)|[|,–—-]\s*(?P<plain>[^|()]+?)|\s+(?P<spaced>[A-Z][^|(),]*,[^|(),]+?))"
    r"\s*(?:[|,–—-]\s*)?$"
)
_PLACE_MAX_WORDS = 5
_NOT_A_PLACE_RE = re.compile(
    r"\b(?:contract\w*|freelanc\w*|intern\w*|full[\s-]?time|part[\s-]?time|permanent|temporary|consult\w*|"
    r"client|project|division|group|subsidiary|formerly|acquired|startup|present|current)\b",
    re.IGNORECASE,
)


def _place_after(line: str, company: str) -> str | None:
    """The place written right after the company on its line: "BONC NETWORK (Gurgaon, India)",
    "ShipFast Logistics, Jaipur", "Acme Corp | Pune"; nothing when anything else follows."""
    at = line.lower().find(company.lower())
    if at < 0:
        return None
    m = _PLACE_AFTER_RE.match(line[at + len(company):])
    return _as_place(m.group("paren") or m.group("plain") or m.group("spaced")) if m else None


def _as_place(text: str) -> str | None:
    """``text`` when it reads as a place ("Gurgaon, India", "Pune", "Riga, Latvia"): a few
    capitalised words, no digits, no dates, no job title or employment type."""
    place = text.strip(" ,.")
    words = place.replace(",", " ").replace("&", " ").split()
    if not words or len(words) > _PLACE_MAX_WORDS or re.search(r"\d", place):
        return None
    if not all(w[0].isupper() for w in words) or _MONTH_YEAR_RE.search(place):
        return None
    if _COMPANY_SUFFIX_RE.match(place) or _NOT_A_PLACE_RE.search(place) or _ROLE_WORD_RE.search(place):
        return None  # "(Pvt Ltd)", "(Contractual)", "| Front End Developer"
    return place


def _place_line(line: str) -> str | None:
    """A line holding only a place, as written under a role's dates ("Cologne, Germany")."""
    s = line.strip().lstrip("#").strip()
    listed = s.endswith(",")  # a list that goes on ("MVC, SQL Server,")
    return _as_place(s) if "," in s and not listed and not _HAS_BULLET_RE.match(s) and "|" not in s else None


def _role_start(lines: list[str], key: str, designation: str | None) -> int | None:
    """The line where the role's entry starts: the company named at the start of a line, or
    followed by the role's title, rather than a mention in the summary ("(BONC Network) before…")."""
    hits = [i for i, ln in enumerate(lines) if key in ln]
    if not hits:
        return None
    title = (designation or "").lower()

    def starts(i: int) -> bool:
        return lines[i].strip().lstrip("#*•-–· |").startswith(key)

    def titled(i: int) -> bool:
        return bool(title) and any(title in ln for ln in lines[i : i + 3])

    # The company starting a line with the title by it ("AlphaFit Founder & Director Present"),
    # before a summary line that only wraps onto the company ("AlphaFit, a gym business run...").
    for test in (lambda i: starts(i) and titled(i), lambda i: starts(i) or titled(i)):
        for i in hits:
            if test(i):
                return i
    return hits[0]


_SENTENCE_MIN_WORDS = 4


def _is_sentence(line: str) -> bool:
    """A point written as a sentence ("Studied practical applications of AI and ML."): a full stop
    after a few words, some of them in lower case. Not a heading in capitals with a stop
    ("Acme Technology, Surat, Gujarat.", "Brightsoft Pvt Ltd.")."""
    words = line.split()
    lower = sum(1 for w in words[1:] if w[:1].islower())
    return (
        line.endswith(".") and len(words) >= _SENTENCE_MIN_WORDS and lower >= 2
        and not _COMPANY_SUFFIX_RE.match(words[-1])
    )


def _drop_next_header(body: list[str]) -> None:
    """Remove the next entry's company and title lines ("1ne Click Online Pvt Ltd.") read just
    before its dates: short lines that start with a capital. A line starting in lower case is the
    end of the role's last bullet, wrapped on the page."""
    while body and not body[-1].strip():
        body.pop()
    for _ in range(_HEADER_MAX_LINES):
        last = body[-1].strip() if body else ""
        starts_entry = bool(last) and (last[0].isupper() or last[0].isdigit())
        if not starts_entry or len(last.split()) > _HEADER_MAX_WORDS or _HAS_BULLET_RE.match(last):
            return
        if _is_sentence(last):
            return  # the role's last point, its bullet mark lost ("Studied practical applications of AI.")
        body.pop()
        while body and not body[-1].strip():
            body.pop()


def _fill_role_text(profile: BONCProfileExtraction, text: str, all_names: list[str]) -> None:
    ee = profile.education_and_experience
    footer = _page_footer_re(profile)
    raw = [ln for ln in text.splitlines() if not (footer and footer.match(ln))]
    lines = [ln.lower() for ln in raw]
    # A place the model wrote as a company ("New York, NY") is no other employer: it is also on
    # every job's date line.
    names = [n.lower() for n in all_names if not ("," in n and _as_place(n))]
    # Another role's title ends this role only where a line starts with it: titles like
    # "Software Developer" also appear inside bullets ("Designation – Consultant (Software Developer)").
    titles = [e.designation.lower() for e in ee.experience if e.designation and len(e.designation) >= 6]
    # Institutes that are only education: under a role's title, one is where the role was done (a
    # training or internship at the job seeker's college), not the start of the education section.
    companies = {e.company_name.lower() for e in ee.experience if e.company_name}
    institutes = {e.institute_name.lower() for e in ee.education if e.institute_name} - companies
    # A "place" that is a skill or tool ("MVC, SQL Server") or the job title is not one.
    listed = {_squash(n) for n in [*ee.tools, *(s.name for s in [*ee.skills.primary, *ee.skills.secondary])] if n}

    def real_place(place: str | None, designation: str | None) -> str | None:
        parts = {_squash(x) for x in place.split(",")} if place else set()
        if not place or parts & listed or _squash(place) == _squash(designation or ""):
            return None
        return place

    for exp in ee.experience:
        # A role the model gave no company ("Head Organizer & Female Coordinator — College
        # Events 2025–2026") is found by its title, when the title is long enough to be its own.
        title_only = not exp.company_name and len(exp.designation or "") >= 12
        if not exp.company_name and not title_only:
            continue
        key = (exp.company_name or exp.designation or "").lower()
        start = _role_start(lines, key, exp.designation)
        if start is None:
            continue
        if not exp.location and exp.company_name:
            exp.location = real_place(_place_after(raw[start], exp.company_name), exp.designation)
        own = {key} | ({exp.designation.lower()} if exp.designation else set())
        body: list[str] = []
        dated = False
        side = False  # inside the other column's block (its heading and short items)
        for i in range(start + 1, min(len(raw), start + 1 + _ROLE_MAX_LINES)):
            low, line = lines[i].strip(), raw[i].strip()
            bare = low.lstrip(" •-*–·")
            named = [n for n in names if n not in own and n in low]
            other = bool(named) or any(bare.startswith(t) for t in titles if t not in own)
            if (
                named and set(named) <= institutes and not any(bare.startswith(t) for t in titles if t not in own)
                and i - start <= _HEADER_MAX_LINES and not any(len(b.strip()) >= _SENTENCE_MIN_CHARS for b in body)
                and not _YEAR_RE.search(line)
            ):
                continue  # "Riverside Institute of Technology, Delhi" under the title: the role's host
            cleaned = _LIST_BULLET_RE.sub("", line).strip()
            heading = (
                line and _ends_section(cleaned)
                and not _DATE_LIKE_RE.search(line) and not _LABEL_VALUE_RE.match(line)
            )
            has_text = any(len(b.strip()) >= _SENTENCE_MIN_CHARS for b in body)
            if heading and not other and not has_text and (_SIDE_HEAD_RE.match(cleaned) or _SUBLABEL_RE.match(cleaned)):
                # Two columns read across: the side column's "SKILLS" (or a "Project" label) sits
                # between the role's header and its bullets. Skip it and its short items.
                side = True
                continue
            if side:
                if line and len(line) < _SENTENCE_MIN_CHARS and not _HAS_BULLET_RE.match(line) and not other:
                    continue  # a side-column item ("AWS", "Team Handling")
                side = False
            if other or heading:
                break
            if i > start + 1 and _EMPLOYER_HEADER_RE.match(line):
                break  # the next employer starts (one the model left out)
            wrote = any(re.search(r"[A-Za-z]{2}", b) for b in body)  # table rules ("|---|") don't count
            if _is_dated_header(line):
                # This role's own dates written after its first bullet ("LLM Intern, Ethara AI" /
                # "•Developed..." / "01/2026 – 06/2026"): not the next entry's.
                # The line starts with its start date: "2016 - 2018" under a role from 2018 is the
                # next (older) entry's.
                own_dates = not dated and bool(exp.from_date) and bare.startswith(exp.from_date.lower())
                if not own_dates and (any(len(b.strip()) >= 40 for b in body) or (dated and wrote)):
                    _drop_next_header(body)  # a later entry's dates: its company/title lines came just before
                    break
                dated = True
                continue  # the role's own dates (and title), or their year on the next table row
            if not wrote and (place := real_place(_place_line(line), exp.designation)):
                exp.location = exp.location or place
                continue  # "Cologne, Germany" under the dates
            if exp.designation and low.strip(" •-*") == exp.designation.lower():
                continue  # the title line under the company
            body.append(raw[i])
        items = [it for it in _role_items(body) if not _LABEL_ONLY_RE.match(it) or len(it) > 60]
        items = [it for it in items if len(it) >= 15 and not (_DATE_LIKE_RE.search(it) and len(it) < 40)]
        if not items:
            continue
        ranked = sorted((i for i, it in enumerate(items) if _outcome_score(it)), key=lambda i: -_outcome_score(items[i]))
        chosen: list[int] = []
        used = 0
        for i in ranked:
            if len(chosen) == _MAX_OUTCOMES or used + len(items[i]) + 3 > KEY_OUTCOMES_MAX_CHARS:
                continue
            chosen.append(i)
            used += len(items[i]) + 3
        if chosen:
            exp.key_outcomes = "\n".join(f"• {items[i]}" for i in sorted(chosen))
        # The description keeps every bullet, the outcomes too: BONC saves a job's description
        # only (UserExperiences has no outcomes column; they are pooled into the profile's 600
        # characters), so a role whose bullets were all outcomes showed an empty description.
        rest, size = [], 0
        for it in items:
            if size + len(it) > _DESCRIPTION_MAX_CHARS:
                if not rest:  # one long paragraph: its start, rather than nothing
                    rest.append(_clip(it, _DESCRIPTION_MAX_CHARS))
                break
            rest.append(it)
            size += len(it) + 1
        if rest:
            exp.description = "\n".join(rest)


# ---------------------------------------------------------------------------
# Education rows the model skipped
# ---------------------------------------------------------------------------
# The 3B model often lists only the degree and drops "10+2 from Rajasthan Board (2004)" rows;
# which rows it keeps changes with tiny numeric differences (CPU vs GPU, prompt cache). Rows in
# the resume's education section that start with a qualification are read here when no model
# entry covers them.
_EDU_HEAD_RE = re.compile(r"^(?:education(?:al)?(?:\s+(?:qualifications?|details|background))?|academics?(?:\s+\w+)?|qualifications?)\s*:?$", re.IGNORECASE)
_DEGREE_START_RE = re.compile(
    r"^(?:10th|12th|10\s*\+\s*2|ssc|hsc|sslc|hslc|x|xii|class\s+(?:x|xii|10|12)|matric\w*|intermediate|"
    r"(?:senior\s+|higher\s+)?secondary|diploma|b\.?\s?e\.?|b\.?\s?tech|m\.?\s?tech|b\.?\s?sc|m\.?\s?sc|b\.?\s?com|m\.?\s?com|"
    r"bca|mca|mba|bba|pgdm|ph\.?\s?d|bachelor\w*|master\w*|post\s*graduat\w*)(?=[\s.(,\-–]|$)",
    re.IGNORECASE,
)
_EDU_SPLIT_RE = re.compile(r"\s+(?:from|at)\s+|\s*[,|]\s*|\s+[-–—]\s+", re.IGNORECASE)
_GRADE_RE = re.compile(r"\d{1,2}(?:\.\d+)?\s*%(?:\s*\([^)]*\))?|\b(?:cgpa|gpa)\s*:?\s*\d+(?:\.\d+)?(?:\s*/\s*\d+)?", re.IGNORECASE)
_EDU_MAX_LINES = 15


def _fill_missing_education(profile: BONCProfileExtraction, text: str) -> None:
    ee = profile.education_and_experience
    lines = [_LIST_BULLET_RE.sub("", ln).strip() for ln in text.splitlines()]
    start = next((i for i, ln in enumerate(lines) if _EDU_HEAD_RE.match(ln)), None)
    if start is None:
        return
    def years(*values: str | None) -> set[str]:
        return {y for v in values if v for y in _YEAR_RE.findall(v)}

    # A row is the model's when its degree is in it ("B.E. (Computer)"), or its institute and
    # year both are: one board can award both the 10th and the 10+2 rows.
    covered = [
        (_squash(e.degree or ""), _squash(e.institute_name or ""), years(e.from_date, e.to_date)) for e in ee.education
    ]
    added = []
    for line in lines[start + 1: start + 1 + _EDU_MAX_LINES]:
        if not line:
            continue
        if _is_heading(line) or (line.upper() == line and len(line) <= 40 and not _DEGREE_START_RE.match(line)):
            break  # the next section
        m = _DEGREE_START_RE.match(line)
        if not m:
            continue
        key = _squash(line)
        year = _YEAR_RE.findall(line)
        if any(
            (len(deg) >= 2 and key.startswith(deg))  # "SSC with 87.80% May 2018" for the model's "SSC"
            or (len(deg) >= 4 and deg in key)
            or (len(inst) >= 5 and inst in key and (not yrs or yrs & set(year)))
            for deg, inst, yrs in covered
        ):
            continue  # the model has this row
        grade = _GRADE_RE.search(line)
        head = _GRADE_RE.sub("", re.sub(r"\(\s*(?:19|20)\d{2}\s*\)", "", line))
        parts = [p.strip(" .-–") for p in _EDU_SPLIT_RE.split(head) if p.strip(" .-–")]
        degree = parts[0] if parts else m.group(0)
        institute = next((p for p in parts[1:] if not _YEAR_RE.search(p) and len(p) >= 3), None)
        added.append({
            "degree": degree, "institute_name": institute, "to_date": year[-1] if year else None,
            "description": grade.group(0).strip() if grade else None,
        })
        covered.append((_squash(degree), _squash(institute or ""), set(year)))
    if added:
        ee.education = ee.education + [EducationItem.model_validate(a) for a in added]


# ---------------------------------------------------------------------------
# Profession, work-mode preferences, OCR-wrapped company names
# ---------------------------------------------------------------------------
_ROLE_WORD_RE = re.compile(
    r"\b(?:engineer|developer|manager|analyst|designer|consultant|specialist|administrator|scientist|"
    r"architect|tester|lead|officer|accountant|teacher|nurse|student|intern|owner|master|executive|"
    r"director|associate|technician|coordinator|programmer|writer|editor|marketer|recruiter|advocate|"
    r"lawyer|pharmacist|assistant|representative|qa|devops|professional|graduate|trainee|head)s?\b",
    re.IGNORECASE,
)


def _headline_title(profile: BONCProfileExtraction, text: str) -> str | None:
    """The title line under the name heading ("Ilze Berzkalne / Software Tester")."""
    first = (profile.basic_details.first_name or "").lower()
    lines = [ln.strip().lstrip("#*").strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines[:_NAME_SCAN_LINES]):
        if first and line.lower().startswith(first):
            title = lines[i + 1] if i + 1 < len(lines) else ""
            if 1 <= len(title.split()) <= 6 and not re.search(r"[\d@|:,/]", title) and _ROLE_WORD_RE.search(title):
                return title
            return None
    return None


def _ground_profession(profile: BONCProfileExtraction, text: str) -> None:
    """The model often leaves ``profession`` empty. Take the title line under the name heading
    ("Ilze Berzkalne / Software Tester"), else the current or most recent job title."""
    networking = profile.networking
    title = _headline_title(profile, text)
    if networking.profession:
        # The resume's own wording: the headline under the name when the model's title is a
        # near copy of it ("Systems Administrator" for "System Administrator"), else the
        # closest spelling in the text.
        if title and SequenceMatcher(None, networking.profession.lower(), title.lower()).ratio() >= 0.85:
            networking.profession = title
        elif networking.profession.lower() not in text.lower():
            networking.profession = _closest_spelling(networking.profession, text) or networking.profession
        return
    if title:
        networking.profession = title
        return
    roles = [e for e in profile.education_and_experience.experience if e.designation]
    current = next((e for e in roles if e.currently_working_here), roles[0] if roles else None)
    if current:
        networking.profession = current.designation


_WORK_MODE_NAMES = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-Site", "inoffice": "On-Site"}
_WORK_MODE = r"(?:remote|hybrid|on[\s-]?site|in[\s-]?office)"
_WORK_MODE_LINE_RE = re.compile(
    rf"^[#*•\s]*(?:(?:preferred\s+)?work\s*(?:mode|preference)s?\s*[:\-]\s*)?"
    rf"({_WORK_MODE}(?:\s*(?:,|/|&|\band\b|\bor\b)\s*{_WORK_MODE})*)\s*"
    r"(?:[·|•,].*|\s+(?:permanent|temporary|full[\s-]?time|part[\s-]?time|contract|freelance|project[\s-]?based)\b.*)?$",
    re.IGNORECASE,
)
_PREFERENCE_HEADING_RE = re.compile(r"\b(?:preferences?|work\s*mode|looking\s+for)\b", re.IGNORECASE)


def _ground_work_modes(profile: BONCProfileExtraction, text: str) -> None:
    """Work modes the resume states as a preference ("Preferences / Remote, Hybrid · Part-time"
    or "Work mode: Remote"). A bare "Remote" elsewhere is usually a job's location, so it only
    counts under a preferences heading."""
    prefs = profile.career_preferences
    if prefs.work_modes:
        return
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        # OCR of two-column resumes puts the section in table cells: "| Hybrid · Part-time |".
        cells = [c.strip() for c in line.strip("|").split("|")] if "|" in line else [line]
        m = next((m for c in cells if (m := _WORK_MODE_LINE_RE.match(c))), None)
        if not m:
            continue
        labelled = bool(re.match(r"^[#*•\s]*(?:preferred\s+)?work\s*(?:mode|preference)", line, re.IGNORECASE))
        if not labelled and not any(_PREFERENCE_HEADING_RE.search(prev) for prev in lines[max(0, i - 3): i]):
            continue
        modes = [_WORK_MODE_NAMES[re.sub(r"[\s-]", "", w.lower())] for w in re.findall(_WORK_MODE, m.group(1), re.IGNORECASE)]
        prefs.work_modes = list(dict.fromkeys(modes))
        prefs.work_mode = prefs.work_modes[0]
        return


_TYPE_AS_TITLE = {"fulltime", "parttime", "contract", "contractual", "internship", "freelance", "temporary", "permanent"}


def _ground_type_as_title(profile: BONCProfileExtraction) -> None:
    """"Full-time" written as the job title: it is the employment type; the title is unknown."""
    for exp in profile.education_and_experience.experience:
        if exp.designation and _squash(exp.designation) in _TYPE_AS_TITLE:
            exp.employment_type = exp.employment_type or _match_enum(exp.designation, EXP_EMPLOYMENT_OPTIONS)
            exp.designation = None
    ee = profile.education_and_experience
    ee.experience = [e for e in ee.experience if e.company_name or e.designation]


_SECTION_HEAD_RE = re.compile(
    r"^[#*\s]*(?:(?P<exp>(?:professional\s+|work\s+|relevant\s+)?(?:experience|employment(?:\s+history)?|work\s+history|internships?))"
    r"|(?P<proj>(?:academic\s+|personal\s+|key\s+)?projects?)"
    r"|(?P<other>education|skills|technical\s+skills|certifications?|summary|profile|achievements|awards|languages|hobbies|interests|references|publications))"
    r"\s*:?\s*$",
    re.IGNORECASE,
)


def _sections(text: str) -> list[tuple[int, str]]:
    """(line index, kind) for each section heading line: "exp", "proj" or "other"."""
    out = []
    for i, line in enumerate(text.splitlines()):
        word = line.strip().lstrip("#* ").rstrip(": ")
        if word == "Project":
            continue  # a sub-label inside a job ("Sr. Developer, Acme / Project / ..."), not a section
        if len(line) <= 40 and (m := _SECTION_HEAD_RE.match(line.strip())):
            out.append((i, m.lastgroup))
    return out


def _drop_project_entries(profile: BONCProfileExtraction, text: str) -> None:
    """Projects listed as jobs: an entry whose name occurs only under a Projects heading (and
    the resume has an Experience section of its own) is a project, not an employer."""
    heads = _sections(text)
    if not any(k == "proj" for _, k in heads) or not any(k == "exp" for _, k in heads):
        return
    lines = [_squash(line) for line in text.splitlines()]

    def section_of(i: int) -> str | None:
        return next((k for j, k in reversed(heads) if j <= i), None)

    def only_in_projects(exp) -> bool:
        name = _squash(exp.company_name or "")
        return bool(name) and {section_of(i) for i, line in enumerate(lines) if name in line} == {"proj"}

    ee = profile.education_and_experience
    ee.experience = [e for e in ee.experience if not only_in_projects(e)]


def _closest_spelling(name: str, text: str) -> str | None:
    """The resume's spelling of a name the model copied with a typo ("Dowlabs" for "Devlabs")."""
    words = re.findall(r"[\w&.'-]+", text)
    n = len(name.split())
    if not n or not words:
        return None
    target = name.lower()
    best, best_ratio, ties = None, 0.0, 0
    for i in range(len(words) - n + 1):
        cand = " ".join(words[i: i + n])
        ratio = SequenceMatcher(None, target, cand.lower()).ratio()
        if ratio > best_ratio + 1e-9:
            best, best_ratio, ties = cand, ratio, 0
        elif abs(ratio - best_ratio) < 1e-9 and cand.lower() != (best or "").lower():
            ties += 1
    return best if best_ratio >= 0.85 and not ties else None


def _ground_spelling(profile: BONCProfileExtraction, text: str) -> None:
    squashed = _squash(text)
    ee = profile.education_and_experience
    for item, attr in [(e, "company_name") for e in ee.experience] + [(e, "institute_name") for e in ee.education]:
        name = getattr(item, attr)
        if name and _squash(name) not in squashed and (fixed := _closest_spelling(name, text)):
            setattr(item, attr, fixed)


def _ground_wrapped_companies(profile: BONCProfileExtraction, text: str) -> None:
    """OCR of two-column resumes yields tables whose cells wrap: "| Senior DBA — Baltic | Dec 2023 |"
    then "| Vault Data Services | 2026 |". The model keeps only the second half of the company."""
    if "|" not in text:
        return
    for exp in profile.education_and_experience.experience:
        company = exp.company_name
        if not company:
            continue
        m = re.search(
            r"(?:—|–|\\|\s-\s|\bat\s)\s*([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,3})\s*\|[^\n]*\n"
            r"(?:\|[-:|\s]*\|\s*\n)?\|\s*" + re.escape(company) + r"\s*\|",
            text,
        )
        if m and _squash(m.group(1)) not in _squash(company):
            exp.company_name = f"{m.group(1)} {company}"


# ---------------------------------------------------------------------------
# Address from the contact line
# ---------------------------------------------------------------------------
_INDIAN_STATES = {
    "andhrapradesh": "Andhra Pradesh", "ap": "Andhra Pradesh", "arunachalpradesh": "Arunachal Pradesh",
    "assam": "Assam", "bihar": "Bihar", "chhattisgarh": "Chhattisgarh", "cg": "Chhattisgarh", "goa": "Goa",
    "gujarat": "Gujarat", "gj": "Gujarat", "haryana": "Haryana", "hr": "Haryana",
    "himachalpradesh": "Himachal Pradesh", "hp": "Himachal Pradesh", "jharkhand": "Jharkhand",
    "karnataka": "Karnataka", "ka": "Karnataka", "kerala": "Kerala", "kl": "Kerala",
    "madhyapradesh": "Madhya Pradesh", "mp": "Madhya Pradesh", "maharashtra": "Maharashtra", "mh": "Maharashtra",
    "manipur": "Manipur", "meghalaya": "Meghalaya", "mizoram": "Mizoram", "nagaland": "Nagaland",
    "odisha": "Odisha", "orissa": "Odisha", "punjab": "Punjab", "pb": "Punjab", "rajasthan": "Rajasthan",
    "rj": "Rajasthan", "sikkim": "Sikkim", "tamilnadu": "Tamil Nadu", "tn": "Tamil Nadu",
    "telangana": "Telangana", "ts": "Telangana", "tripura": "Tripura", "uttarpradesh": "Uttar Pradesh",
    "up": "Uttar Pradesh", "uttarakhand": "Uttarakhand", "uk": "Uttarakhand", "westbengal": "West Bengal",
    "wb": "West Bengal", "delhi": "Delhi", "newdelhi": "Delhi", "dl": "Delhi", "ncr": "Delhi",
    "jammuandkashmir": "Jammu and Kashmir", "jk": "Jammu and Kashmir", "ladakh": "Ladakh",
    "chandigarh": "Chandigarh", "puducherry": "Puducherry", "pondicherry": "Puducherry",
}
_COUNTRIES = {"india": "India", "bharat": "India", "usa": "United States", "unitedstates": "United States",
              "uk": "United Kingdom", "unitedkingdom": "United Kingdom", "uae": "United Arab Emirates",
              "canada": "Canada", "australia": "Australia", "germany": "Germany", "singapore": "Singapore"}
_PLACE_PART = r"[A-Z][A-Za-z .'-]{1,30}"
_CONTACT_PLACE_RE = re.compile(
    rf"^(?:(?:address|location|city)\s*[:\-]\s*)?({_PLACE_PART}),\s*({_PLACE_PART})(?:,\s*({_PLACE_PART}))?(?:[,\s-]+(\d{{6}}))?$",
    re.IGNORECASE,
)


def _contact_place(text: str) -> dict[str, str] | None:
    """City/state/country written in the header ("Coimbatore, Tamil Nadu", "Aurangabad, MH, India")."""
    lines = [ln.strip().lstrip("#*").strip() for ln in text.splitlines() if ln.strip()][:_NAME_SCAN_LINES]
    for line in lines:
        # Icons often come out as ":" (" : Coimbatore, Tamil Nadu :+91 ..."), so " :" separates too.
        for seg in re.split(r"\s*(?:\||·|•|—|–|\s-\s|\s:)\s*|\s{2,}", line):
            m = _CONTACT_PLACE_RE.match(seg.strip(" :"))
            if not m:
                continue
            city, second, third, pin = (m.group(i) for i in range(1, 5))
            key2, key3 = _squash(second), _squash(third or "")
            if key2 in _INDIAN_STATES and (not third or _COUNTRIES.get(key3) == "India"):
                place = {"city": city.strip(), "state": _INDIAN_STATES[key2], "country": "India"}
            elif key2 in _COUNTRIES and not third and key2 != "uk":
                place = {"city": city.strip(), "country": _COUNTRIES[key2]}
            else:
                continue
            if pin:
                place["pincode"] = pin
            return place
    return None


def _shift_address_levels(profile: BONCProfileExtraction, text: str) -> None:
    """An Indian state written as the country ("Country: West Bengal, State: Purulia, City:
    Karmadih" for "vill-Hensla, P.O-Karmadih, Dist-Purulia, West Bengal"): each value moves one
    level down, and the old city (a village or post office) joins the street."""
    addr = profile.basic_details.primary_address
    state = _INDIAN_STATES.get(_squash(addr.country or ""))
    if not state:
        return
    old_city = addr.city
    addr.country, addr.state, addr.city = "India", state, addr.state
    if old_city and old_city.lower() in text.lower() and old_city.lower() not in (addr.street_area_locality or "").lower():
        addr.street_area_locality = ", ".join(p for p in (addr.street_area_locality, old_city) if p)


def _clean_address_levels(profile: BONCProfileExtraction) -> None:
    """One value written into two levels ("Roorkee / Roorkee", "Bengaluru / India / India") and a
    PIN code written as the city ("248001"): the repeated or numeric level is left empty."""
    addr = profile.basic_details.primary_address
    if addr.city and re.fullmatch(r"[\d\s-]{4,10}", addr.city.strip()):
        addr.city = None
    if addr.state and _squash(addr.state) in {_squash(addr.city or ""), _squash(addr.country or "")}:
        addr.state = None
    if addr.city and _squash(addr.city) == _squash(addr.country or ""):
        addr.city = None


def _ground_address(profile: BONCProfileExtraction, text: str) -> None:
    """Fill the primary address from the header's "City, State[, Country]" when the model left
    the city empty or put it in the street field."""
    _shift_address_levels(profile, text)
    _clean_address_levels(profile)
    place = _contact_place(text)
    if not place:
        return
    addr = profile.basic_details.primary_address
    city = _squash(place["city"])
    if addr.city and _squash(addr.city) != city:
        return  # the model read a different (likely fuller) address: keep it
    if addr.street_area_locality and _squash(addr.street_area_locality) == city:
        addr.street_area_locality = None
    for field, value in place.items():
        current = getattr(addr, field)
        # A state abbreviation ("MH") becomes its full name.
        if not current or (field == "state" and _INDIAN_STATES.get(_squash(current)) == value):
            setattr(addr, field, value)


# ---------------------------------------------------------------------------
# Phone numbers
# ---------------------------------------------------------------------------
_PHONE_MIN_DIGITS = 7
_PHONE_NATIONAL_DIGITS = 10


def _phone_key(number: str | None) -> str | None:
    """Digits that identify a phone number regardless of formatting and country prefix:
    "+91 98765 43210", "0091-9876543210", "09876543210" and "9876543210" share one key."""
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < _PHONE_MIN_DIGITS:
        return None
    return digits[-_PHONE_NATIONAL_DIGITS:]


def same_phone_number(a: str | None, b: str | None) -> bool:
    key = _phone_key(a)
    return key is not None and key == _phone_key(b)


_PHONE_IN_TEXT_RE = re.compile(r"\(?\+?\(?\d[\d\s().-]{5,20}\d")  # "(+91) 75750 31029" keeps its bracket


def _ground_phone_format(profile: BONCProfileExtraction, text: str) -> None:
    """The alternate number as the resume writes it: the model, writing its reply on one line,
    sometimes drops the number's own spaces ("+1 555-0136" became "+15550136")."""
    basic = profile.basic_details
    digits = re.sub(r"\D", "", basic.alternate_phone_number or "")
    if len(digits) < 7:
        return
    for m in _PHONE_IN_TEXT_RE.finditer(text):
        if re.sub(r"\D", "", m.group(0)) == digits:
            basic.alternate_phone_number = m.group(0).strip()
            return


_PHONE_SPLIT_RE = re.compile(r"\s*(?:/|,|;|\||\bor\b)\s*", re.IGNORECASE)


def _split_phone_numbers(value: str | None) -> list[str]:
    """Numbers the resume writes together ("+91 9123838162/8768114913"), each as written."""
    parts = [p.strip() for p in _PHONE_SPLIT_RE.split(value or "") if p.strip()]
    return [p for p in parts if len(re.sub(r"\D", "", p)) >= 7]


def _drop_primary_phone(profile: BONCProfileExtraction, primary_phone: str | None) -> None:
    """The resume's number is usually the one the user signed up with; it is not an alternate.
    Two numbers in one ("9123838162/8768114913"): the alternate is the one that isn't the
    registered number, else the second (the first is the main contact)."""
    basic = profile.basic_details
    numbers = _split_phone_numbers(basic.alternate_phone_number)
    if len(numbers) > 1:
        others = [n for n in numbers if not same_phone_number(n, primary_phone)]
        basic.alternate_phone_number = others[0] if len(others) < len(numbers) else numbers[1]
    if same_phone_number(basic.alternate_phone_number, primary_phone):
        basic.alternate_phone_number = None


_EXP_YEARS_RE = re.compile(
    r"(?:total\s+(?:work\s+)?experience\s*[:\-]?\s*(\d{1,2}(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)"
    r"|(\d{1,2}(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:relevant\s+|work\s+|industry\s+|total\s+)?experience\b)",
    re.IGNORECASE,
)
_EXP_MONTHS_RE = re.compile(r"(\d{1,2})\s*(?:years?|yrs?)\s*(?:and\s+)?(\d{1,2})\s*(?:months?|mos?)", re.IGNORECASE)
_FRESHER_RE = re.compile(r"\b(?:fresher|entry[\s-]level|recent\s+graduate)\b", re.IGNORECASE)
_JOIN_IMMEDIATELY_RE = re.compile(
    r"\b(?:immediate\s+joiner|available\s+immediately|can\s+join\s+immediately|notice\s+period\s*[:\-]\s*immediate)\b",
    re.IGNORECASE,
)
_SERVING_NOTICE_RE = re.compile(
    r"\b(?:currently\s+serving\s+(?:my\s+)?notice(?:\s+period)?|serving\s+(?:my\s+)?notice(?:\s+period)?|on\s+notice\s+period)\b",
    re.IGNORECASE,
)
_NOTICE_VALUE_RE = re.compile(r"\bnotice(?:\s+period)?\s*[:\-]?\s*(\d{1,3})\s*(days?|weeks?|months?)\b", re.IGNORECASE)
_RELOCATE_RE = re.compile(r"\b(?:open\s+to\s+relocat(?:e|ion)|willing\s+to\s+relocate)\b", re.IGNORECASE)
_TARGET_ROLES_LINE_RE = re.compile(r"^[#*•\s]*(?:target|desired|preferred)\s+roles?\s*[:\-]\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_PREF_LOCATIONS_LINE_RE = re.compile(r"^[#*•\s]*preferred\s+locations?\s*[:\-]\s*(.+)$", re.IGNORECASE | re.MULTILINE)


_MONTH_NUMS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _parse_ym(value: str | None, *, default_month: int = 1) -> int | None:
    """Convert a partial or full date string into an integer month index ``year * 12 + (month - 1)``."""
    if not value:
        return None
    s = value.strip()
    if m := re.fullmatch(r"(\d{4})-(\d{1,2})(?:-\d{1,2})?", s):
        y, mo = int(m.group(1)), int(m.group(2))
    elif m := re.fullmatch(r"\d{1,2}[-/.](\d{1,2})[-/.](\d{4})", s):
        y, mo = int(m.group(2)), int(m.group(1))
    elif m := re.fullmatch(r"(\d{1,2})[-/.](\d{4})", s):
        y, mo = int(m.group(2)), int(m.group(1))
    elif m := re.fullmatch(r"(?:19|20)\d{2}", s):
        y, mo = int(s), default_month
    else:
        ym = re.search(r"\b((?:19|20)\d{2})\b", s)
        if not ym:
            return None
        y = int(ym.group(1))
        mm = next((n for k, n in _MONTH_NUMS.items() if re.search(rf"\b{k}\w*", s, re.IGNORECASE)), None)
        mo = mm if mm is not None else default_month
    if not (1950 <= y <= 2100 and 1 <= mo <= 12):
        return None
    return y * 12 + (mo - 1)


def _estimate_experience_years(experiences: list) -> float | None:
    """Sum non-overlapping months across non-internship roles."""
    today = date.today()
    now_m = today.year * 12 + (today.month - 1)
    intervals: list[tuple[int, int]] = []
    for exp in experiences:
        if (exp.employment_type or "").lower() == "internship":
            continue
        if exp.designation and re.search(r"\bintern\b", exp.designation, re.IGNORECASE):
            continue
        start = _parse_ym(exp.from_date, default_month=1)
        if start is None or start > now_m:
            continue
        if exp.currently_working_here:
            end = now_m
        else:
            end = _parse_ym(exp.to_date, default_month=12)
            if end is None:
                continue
            end = min(end, now_m)
        if end >= start:
            intervals.append((start, end + 1))  # inclusive month span
    if not intervals:
        return None
    intervals.sort()
    merged: list[list[int]] = []
    for s, e in intervals:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    months = sum(e - s for s, e in merged)
    return round(min(60.0, months / 12.0), 1) if months > 0 else None


def _years_since(start: str | None, text: str, *, today: date | None = None) -> float | None:
    """Years from the start of the candidate's first job until today, when that date is real:
    parseable, not in the future, and its year is written in the resume."""
    if not start:
        return None
    first = _parse_ym(start, default_month=1)
    year = re.search(r"(?:19|20)\d{2}", start)
    if first is None or not year or year.group(0) not in text:
        return None
    today = today or date.today()
    now_m = today.year * 12 + (today.month - 1)
    if first > now_m:
        return None
    return round(min(60.0, (now_m - first + 1) / 12.0), 1)


def _has_month(value: str | None) -> bool:
    first = _parse_ym(value, default_month=1)
    return first is not None and first == _parse_ym(value, default_month=7)


_MONTH_YEAR = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s*(?:(?:19|20)\d{2}|['’]\s*(?:(?:19|20)\d{2}|\d{2})\b)"  # "Jul 2022", "Jul'22", "Jul'2022"
_DATE_TOKEN = rf"(?:{_MONTH_YEAR}|\d{{1,2}}[/.-](?:19|20)\d{{2}}|(?:19|20)\d{{2}}[/.-]\d{{1,2}}|(?:19|20)\d{{2}})"
# The start of a date range: "Nov 2019 – Mar 2021", "03/2018 - Present", and "Aug 2019 - Nov" whose
# end year went to the next line (or the next table row) when the PDF was read.
_RANGE_START_RE = re.compile(
    rf"(?<![\w/.-])({_DATE_TOKEN})\s*(?:-|–|—|\bto\b|\btill\b|\buntil\b)"
    rf"(?=\s*(?:$|\||{_DATE_TOKEN}|present|current|now|today|till|to\s+date|ongoing|"
    rf"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b))",
    re.IGNORECASE,
)
_EXP_HEAD_RE = re.compile(
    r"^(?:(?:professional|work|relevant)\s*)?(?:experience|employment(?:\s*history)?|work\s*history|career\s*history)$",
    re.IGNORECASE,
)
# Sections whose own dates are not jobs. Other headings (skills, languages, preferences) do not
# end the job list: in two-column resumes the side column's headings sit between the jobs.
_DATED_HEAD_RE = re.compile(
    r"^(?:education|academics?|qualifications?|(?:academic\s*|personal\s*|key\s*)?projects?|"
    r"certifications?|certificates?|courses|trainings?|awards|achievements|publications|volunteering)$",
    re.IGNORECASE,
)


_INTERN_LINE_RE = re.compile(r"\b(?:intern(?:ship)?s?|trainee|apprentice(?:ship)?)\b", re.IGNORECASE)


_SPLIT_CAPS_RE = re.compile(r"[A-Z]+(?: [A-Z]+)+")


def _heading_cells(line: str) -> list[tuple[int | None, str]]:
    """A line's possible heading text with its column: (None, text) for a plain line
    ("## EXPERIENCE"), (index, text) for each cell of a table row ("| EXPERIENCE | | SKILLS |",
    how two-column resumes come out of the PDF reader)."""
    s = line.strip()
    clean = lambda c: c.strip().lstrip("#* ").rstrip(": ").strip()  # noqa: E731
    if not s.startswith("|"):
        cells = [(None, clean(s))] if 0 < len(s) <= 40 else []
    else:
        cells = [(i, clean(c)) for i, c in enumerate(s.strip("|").split("|")) if 0 < len(c.strip()) <= 40]
    # A heading the PDF reader split inside its words ("EXPERI E N CE", "EDUCATIO N") is tried joined up.
    return cells + [(i, w.replace(" ", "")) for i, w in cells if " " in w and _SPLIT_CAPS_RE.fullmatch(w)]


def _experience_section_starts(text: str) -> list[str]:
    """Start dates of the date ranges in the resume's Experience section: from an Experience
    heading to the next heading of a section with dates of its own (Education, Projects,
    Certifications). In a two-column layout only a heading in the Experience heading's own
    column (or a full-width one) ends it: the side column's "Certificates" sits between the jobs.
    Read from the text itself, so total experience doesn't depend on the model listing the older
    roles' dates (smaller models skip that list). Without an Experience heading nothing is read:
    education and project dates must not count as jobs."""
    starts: list[str] = []
    in_exp, exp_col = False, None
    for line in text.splitlines():
        cells = _heading_cells(line)
        if head := next(((i, w) for i, w in cells if _EXP_HEAD_RE.match(w)), None):
            in_exp, exp_col = True, head[0]
            continue
        if any(_DATED_HEAD_RE.match(w) and (i is None or exp_col is None or i == exp_col) for i, w in cells):
            in_exp = False
        if in_exp and not _INTERN_LINE_RE.search(line):  # internships are not work experience
            starts += [m.group(1) for m in _RANGE_START_RE.finditer(line)]
    return starts


def _career_years(experiences: list, earlier_starts: list[str] | None, text: str) -> float | None:
    """Total experience when autofill keeps only the latest roles: from the start of the oldest
    role until today. The older roles' start dates come from the model (``earlier_starts``) and from
    the resume's Experience section (``_experience_section_starts``: smaller models skip the list).
    Only dates that are real (see ``_years_since``) and not newer than the roles kept count;
    otherwise the kept roles are added up. The section's dates count only when it lists jobs
    besides the ones kept: with just those, "until today" would stretch a job that ended long ago.
    When the kept roles' dates name a month, a bare year ("2017", "2017 - 2019") is ignored: in
    testing those were the education years of candidates with no older role."""
    from_roles = _estimate_experience_years(experiences)
    kept = [m for m in (_parse_ym(e.from_date, default_month=1) for e in experiences) if m is not None]
    need_month = any(_has_month(e.from_date) for e in experiences)

    def usable(d: str) -> int | None:
        m = _parse_ym(d, default_month=1)
        ok = m is not None and (not kept or m <= min(kept)) and (_has_month(d) or not need_month)
        return m if ok else None

    from_text: list[str] = []
    if kept and from_roles:  # no (non-intern) role kept: nothing to extend
        section = [d for d in map(_full_year, _experience_section_starts(text)) if d and (_has_month(d) or not need_month)]
        if {_parse_ym(d, default_month=1) for d in section} - {None, *kept}:  # other jobs listed
            from_text = section
    older = [(m, d) for d in [*(earlier_starts or []), *from_text] if (m := usable(d)) is not None]
    for _, d in sorted(older):  # the oldest real one
        since = _years_since(d, text)
        if since is not None:
            return max(since, from_roles or 0.0)
    return from_roles


def _ground_job_profile(profile: BONCProfileExtraction, text: str, earlier_starts: list[str] | None = None) -> None:
    """Ground Job Profile fields (fresher, total experience, notice period, relocation, roles) from explicit resume text.
    ``earlier_starts``: start dates of the roles autofill left out (it keeps the latest two), so
    total experience covers the whole career rather than only the roles kept."""
    jp = profile.job_profile
    ee = profile.education_and_experience

    if jp.total_experience_years is None:
        m_ym = _EXP_MONTHS_RE.search(text)
        m_yr = _EXP_YEARS_RE.search(text)
        if m_ym:
            yrs, mos = int(m_ym.group(1)), min(11, int(m_ym.group(2)))
            jp.total_experience_years = round(yrs + mos / 12.0, 1)
        elif m_yr:
            val = float(m_yr.group(1) or m_yr.group(2))
            if 0 <= val <= 60:
                jp.total_experience_years = round(val, 1)
        else:
            jp.total_experience_years = _career_years(ee.experience, earlier_starts, text)

    non_intern_roles = [e for e in ee.experience if (e.employment_type or "").lower() != "internship"]
    if not jp.is_fresher and not non_intern_roles and (
        _FRESHER_RE.search(text) or (ee.education and jp.total_experience_years in (None, 0.0))
    ):
        if _FRESHER_RE.search(text) or not ee.experience:
            jp.is_fresher = True
            if jp.total_experience_years is None:
                jp.total_experience_years = 0.0

    if not jp.join_immediately and _JOIN_IMMEDIATELY_RE.search(text):
        jp.join_immediately = True
    if not jp.serving_notice_period and _SERVING_NOTICE_RE.search(text):
        jp.serving_notice_period = True
    if jp.notice_period_value is None and (m_notice := _NOTICE_VALUE_RE.search(text)):
        val = int(m_notice.group(1))
        unit_raw = m_notice.group(2).lower()
        unit = "Days" if unit_raw.startswith("day") else "Weeks" if unit_raw.startswith("week") else "Months"
        if val >= 0:
            jp.notice_period_value = val
            jp.notice_period_unit = unit

    if not jp.open_to_relocation and _RELOCATE_RE.search(text):
        jp.open_to_relocation = True
        profile.career_preferences.open_to_relocation = True

    if not jp.target_roles and (m_roles := _TARGET_ROLES_LINE_RE.search(text)):
        roles = [r.strip(" .") for r in re.split(r"[,/|;]+", m_roles.group(1)) if r.strip(" .")]
        jp.target_roles = roles[:MAX_TARGET_ROLES]

    if not jp.preferred_locations and (m_locs := _PREF_LOCATIONS_LINE_RE.search(text)):
        locs = [loc.strip(" .") for loc in re.split(r"[,/|;]+", m_locs.group(1)) if loc.strip(" .")]
        jp.preferred_locations = locs[:10]


_MONTH_WORD = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_MONTH_YEAR_RE = re.compile(rf"\b{_MONTH_WORD}\s*'?\s*(?:19|20)?\d{{2}}\b", re.IGNORECASE)
_DATE_BITS_RE = re.compile(
    rf"\b{_MONTH_WORD}\s*'?\s*(?:19|20)?\d{{2}}\b|\b(?:19|20)\d{{2}}\b|\b(?:present|current|now)\b|\s[-–—]+(?=\s|$)",
    re.IGNORECASE,
)


_WORK_MODE_RE = re.compile(
    r"(?:virtual|remote|remotely|online|on[\s-]?site|hybrid|wfh|work\s+from\s+home|in[\s-]?office)", re.IGNORECASE
)


def _company_line_titles(profile: BONCProfileExtraction, text: str) -> None:
    """A company line written "Pickl.AI – TransOrg Analytics." read as company "Pickl.AI" and title
    "TransOrg Analytics": a "title" with no job word that follows the company on its own line is
    part of the company; the title is then the next line's ("Summer Intern | 6 Weeks")."""
    lines = [ln.strip() for ln in text.splitlines()]
    for exp in profile.education_and_experience.experience:
        company, title = (exp.company_name or "").strip(), (exp.designation or "").strip()
        if not company or not title or _ROLE_WORD_RE.search(title):
            continue
        line_re = re.compile(rf"^{re.escape(company)}\s*[-–—|,]\s*{re.escape(title)}\s*\.?$", re.IGNORECASE)
        at = next((i for i, ln in enumerate(lines) if line_re.match(ln)), None)
        if at is None:
            continue
        # Only with the real title on a line below: otherwise the "title" may be one in another
        # language ("Thực tập Sinh"), and nothing is changed.
        for ln in [x for x in lines[at + 1 : at + 4] if x][:2]:
            head = re.split(r"\s*(?:\||—|–|,)\s*", ln)[0].strip()
            if head and _ROLE_WORD_RE.search(head) and len(head.split()) <= _HEADER_MAX_WORDS:
                exp.company_name, exp.designation = lines[at].rstrip(" ."), head
                break


def _clean_experience_entries(profile: BONCProfileExtraction, text: str = "") -> None:
    """Fix two slips of the latest-jobs list: dates caught in a company name (a scanned table
    splits "Saulriets Quality | Nov 2023 - | Labs"), and a course or certificate written as a job
    (its "company" is a certification's name or issuer in the same reply)."""
    ee = profile.education_and_experience
    # A work mode or place written as the employer ("virtual", from the line under the dates) is no job.
    ee.experience = [e for e in ee.experience if not _WORK_MODE_RE.fullmatch((e.company_name or "").strip(" .,"))]
    for exp in ee.experience:
        name = exp.company_name or ""
        if _MONTH_YEAR_RE.search(name):
            cleaned = re.sub(r"\s{2,}", " ", _DATE_BITS_RE.sub(" ", name)).strip(" -–—,|")
            if cleaned:
                exp.company_name = cleaned
    # A place read as a job of its own (the "Gurgaon, Haryana" line under a role's dates, no
    # company) is that role's location.
    kept: list = []
    for exp in ee.experience:
        place = None if (exp.company_name or "").strip() else _as_place(exp.designation or "")
        if place:
            if kept and not kept[-1].location:
                kept[-1].location = place
            continue
        # No company and no dated period: a title from the headline or the summary ("Software
        # Developer Intern" a student is looking for), not a job held.
        if not (exp.company_name or "").strip() and not re.search(r"\d", f"{exp.from_date or ''}{exp.to_date or ''}"):
            continue
        # A job simulation or a course ("Data Science Job Simulation", "Tata (Forage)",
        # "Backend Engineering curriculum" at Boot.dev) is training, not a job held.
        if _NOT_A_JOB_RE.search(f"{exp.designation or ''} | {exp.company_name or ''}"):
            continue
        kept.append(exp)
    ee.experience = kept
    cert_names = {
        _squash(v) for c in ee.certifications for v in (c.name, c.issuer) if v and len(_squash(v)) > 3
    }
    if cert_names:
        ee.experience = [
            e for e in ee.experience
            if _squash(e.company_name or "") not in cert_names or _job_line_in_text(e, text)
        ]


_NOT_A_JOB_RE = re.compile(
    r"\bjob\s+simulations?\b|\bvirtual\s+experience\b|\(forage\)|^forage\b|\|\s*forage\s*$|\bcurriculum\b",
    re.IGNORECASE,
)
_CERT_LINE_RE = re.compile(r"certif|\bcourse\b|training|forage|simulation|virtual\s+experience", re.IGNORECASE)


def _job_line_in_text(exp, text: str) -> bool:
    """The resume names this job on a line of its own: its title (as a whole word, so "Data
    Science Intern" is not "Data Science Internship") with its company, and nothing about a
    certificate or course on that line. Such a job stays even when the company also issued
    one of the person's certificates ("Data Science Internship Certificate – Jyesta")."""
    company, title = (exp.company_name or "").strip().lower(), (exp.designation or "").strip()
    if not company or not title or not text:
        return False
    title_re = re.compile(r"(?<!\w)" + re.escape(title) + r"(?!\w)", re.IGNORECASE)
    return any(
        company in ln.lower() and title_re.search(ln) and not _CERT_LINE_RE.search(ln)
        for ln in text.splitlines()
    )


# ---------------------------------------------------------------------------
# Slips of small models on scrambled (two-column, scanned) resumes
# ---------------------------------------------------------------------------
def _complete_cut_names(profile: BONCProfileExtraction, text: str) -> None:
    """A name cut short ("Tobia" for "Tobiah"): the resume's first lines hold the full word."""
    b = profile.basic_details
    head = "\n".join(text.splitlines()[:_NAME_SCAN_LINES])
    for field in ("first_name", "last_name"):
        name = (getattr(b, field) or "").strip()
        # An initial ("V") is not a cut name, and an email ("jayanthivk@") is not a name.
        if len(name) < 3 or " " in name or re.search(rf"\b{re.escape(name)}\b", head, re.IGNORECASE):
            continue
        word = rf"(?<![@.\w]){re.escape(name[0].upper())}(?i:{re.escape(name[1:])}[a-z]{{1,3}})\b(?![@.]\w)"
        found = {m.group(0) for m in re.finditer(word, head)}
        if len({f.lower() for f in found}) == 1:
            setattr(b, field, _display_case(max(found, key=lambda f: f[1:2].islower())))


_PHONE_LEAD_RE = re.compile(r"\s*(\+?[\d\s().oO-]*\d)")


def _clean_alternate_phone(profile: BONCProfileExtraction) -> None:
    """Only the number: a scan's "+1 555-o141 Dusseldorf" (a letter o for a zero, then the city)."""
    basic = profile.basic_details
    m = _PHONE_LEAD_RE.match(basic.alternate_phone_number or "")
    if not m:
        return
    number = re.sub(r"(?<=[\d\s-])[oO](?=[\d\s-])", "0", m.group(1)).strip()
    if len(re.sub(r"\D", "", number)) >= _PHONE_MIN_DIGITS:
        basic.alternate_phone_number = number


_COMPANY_SUFFIX_RE = re.compile(r"^(?:inc|llc|ltd|limited|gmbh|co|corp|llp|plc|ag|sa|pvt)\b", re.IGNORECASE)
_MONTHS_RE = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"


def _looks_like_place(company: str, text: str) -> bool:
    """"Heilbronn, Germany", or "Forge Dusseldorf" written in the resume as "Forge Dusseldorf, Germany"."""
    if m := re.fullmatch(r"[A-Z][\w-]+(?:\s[A-Z][\w-]+)?,\s*([A-Z][\w .-]+)", company.strip()):
        return not _COMPANY_SUFFIX_RE.match(m.group(1))
    m = re.search(re.escape(company) + r",\s*([A-Z][a-z]+)", text)
    return bool(m) and len(company.split()) <= 2 and not _COMPANY_SUFFIX_RE.match(m.group(1))


_AFTER_TITLE_RE = (
    r"\s*(?:—|–|\\|\s-\s|@|\bat\b|,)\s*([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,4}?)"
    rf"\s*(?:\||$|\b{_MONTHS_RE}\s+(?:19|20)\d{{2}}|\b(?:19|20)\d{{2}})"
)


def _company_after_title(title: str, text: str) -> str | None:
    """The employer named after the job title on its line ("Cloud Platform Engineer / Halberstadt"
    with a backslash, "Quality Assurance Engineer — Hollerbach")."""
    m = re.search(
        re.escape(title) + _AFTER_TITLE_RE,
        text, re.IGNORECASE | re.MULTILINE,
    )
    return m.group(1).strip() if m and not _looks_like_place(m.group(1), text) else None


def _repair_misplaced_companies(profile: BONCProfileExtraction, text: str) -> None:
    """A location or the job title written as the company (the layout scattered the real one).
    The line with the job title usually names the employer after a separator."""
    for exp in profile.education_and_experience.experience:
        company, title = exp.company_name or "", exp.designation or ""
        if not company or not title:
            continue
        is_title = SequenceMatcher(None, _squash(company), _squash(title)).ratio() >= 0.85
        if not (is_title or _looks_like_place(company, text)):
            continue
        found = _company_after_title(title, text)
        if found and _squash(found) != _squash(company):
            exp.company_name = found


_NAME_PART = r"[A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,2}"
_END_TOKEN = rf"(?:present|current|now|{_MONTHS_RE}\s+(?:19|20)\d{{2}}|(?:19|20)\d{{2}})"


def _complete_cut_company(profile: BONCProfileExtraction, text: str) -> None:
    """The rest of a company name a table cell or a date split off:
    - "Software Test Engineer Wexford Quality May 2024 - Foundry Present" (the model: "Foundry");
    - "— Hollerbach | Dec 2024 - | • TypeScript | Quality Labs | Present |" (the cell before the end date);
    - "\\ Halberstadt | | Dec 2023 - Jan |" with "| Datawerk | | 2025 |" in the next table row."""
    lines = text.splitlines()
    for exp in profile.education_and_experience.experience:
        name, title = (exp.company_name or "").strip(), (exp.designation or "").strip()
        if not name:
            continue
        esc = re.escape(name)
        if title and (m := re.search(
            re.escape(title) + rf"\s+({_NAME_PART})\s+{_MONTHS_RE}\s+(?:19|20)\d{{2}}\s*[-–]\s*{esc}\s+{_END_TOKEN}",
            text, re.IGNORECASE,
        )):
            exp.company_name = f"{m.group(1)} {name}"
            continue
        for i, line in enumerate(lines):
            if not re.search(rf"(?:—|–|\\|\s-\s)\s*{esc}\s*\|", line):
                continue
            if m := re.search(rf"\|\s*({_NAME_PART})\s*\|\s*{_END_TOKEN}\s*\|", line, re.IGNORECASE):
                if _squash(m.group(1)) not in _squash(name) and "•" not in m.group(1):
                    exp.company_name = f"{name} {m.group(1)}"
                    break
            rows = [ln for ln in lines[i + 1: i + 3] if not re.fullmatch(r"\s*\|[-:|\s]*\|?\s*", ln)]
            wrapped = re.search(rf"[-–]\s*{_MONTHS_RE}\s*\|\s*$", line, re.IGNORECASE)  # the year went to the next row
            if wrapped and rows and (m := re.match(rf"\s*\|\s*({_NAME_PART})\s*\|", rows[0])) and not re.search(r"[\d,]", m.group(1)):
                exp.company_name = f"{name} {m.group(1)}"
            break


def _fix_company_split_across_jobs(profile: BONCProfileExtraction, text: str) -> None:
    """One company split over two jobs by a wrapped table cell: job 1 "Brightford", job 2
    "Brightford Conduit Systems" (rebuilt from the wrap, but the wrap was job 1's). The full name
    goes to job 1; job 2's employer is read from its own title line."""
    exps = profile.education_and_experience.experience
    for i, a in enumerate(exps):
        for b in exps[i + 1:]:
            na, nb = (a.company_name or "").strip(), (b.company_name or "").strip()
            if na and nb.lower().startswith(na.lower() + " ") and b.designation:
                found = _company_after_title(b.designation, text)
                if found and not nb.lower().startswith(found.lower()):
                    a.company_name, b.company_name = nb, found


def _merge_split_jobs(profile: BONCProfileExtraction) -> None:
    """One job written twice when its company wrapped: ("Brightford", title, Sep 2023) and
    ("Brightford Conduit Systems", no title, no dates). Kept once, with the full name."""
    ee = profile.education_and_experience
    out: list = []
    for exp in ee.experience:
        key = _squash(exp.company_name or "")
        twin = next(
            (o for o in out if key and _squash(o.company_name or "") and
             (key in _squash(o.company_name or "") or _squash(o.company_name or "") in key)),
            None,
        )
        empty = lambda e: not e.designation and not e.from_date  # noqa: E731
        if twin is not None and (empty(exp) or empty(twin)):
            full = max((twin.company_name or "", exp.company_name or ""), key=len)
            if empty(twin):
                out[out.index(twin)] = exp
                twin = exp
            twin.company_name = full
            continue
        out.append(exp)
    ee.experience = out


_INSTITUTE_PLACE_RE = re.compile(r",\s*[A-Z][\w .'-]{1,30},\s*[A-Z][\w .'-]{1,30}$")
_INSTITUTE_WORD_RE = re.compile(
    r"\b(?:universit\w*|college|institute|academy|school|polytechnic|lyceum|fachhochschule|hochschule)\b", re.IGNORECASE
)


_INSTITUTE_PHRASE = (
    r"((?:[A-Z][\w'&.-]*\s+){0,4}(?:University|College|Institute|Academy|School|Polytechnic|Lyceum)"
    r"(?:\s+(?:of|for|and)(?:\s+[A-Z][\w'&.-]*){1,4})?)"
)


_QUALIFICATION_RE = re.compile(
    r"^(?:(?:professional|associate|advanced|graduate|postgraduate|foundation|higher\s+national)\s+)?"
    r"(?:diploma|certificate|degree|associate)\b",
    re.IGNORECASE,
)


_HEADING_WORD_RE = re.compile(
    r"(?:skills?|education|experience|projects?|certifications?|certificates?|languages?|summary|"
    r"profile|hobbies|interests|references|achievements|awards)",
    re.IGNORECASE,
)


def _is_qualification(text: str) -> bool:
    """A degree, diploma or certificate name ("BSc ...", "Bachelor of ...", "Professional Diploma ...")."""
    return bool(text) and bool(_DEGREE_START_RE.match(text) or _QUALIFICATION_RE.match(text))


def _clean_education_entries(profile: BONCProfileExtraction, text: str) -> None:
    """The same qualification written twice; "Institute, City, Country" (the location belongs
    to its own field, not the institute's name); the degree written as the institute ("BSc in
    Software Engineering", the institute follows it in the text); and a stray piece of a wrapped
    line ("Fundamentals": no institution word, no degree, no year)."""
    ee = profile.education_and_experience
    seen, out = set(), []
    for edu in ee.education:
        name = edu.institute_name or ""
        if name and not _INSTITUTE_WORD_RE.search(name):
            if len(name.split()) == 1 and not (edu.degree or edu.field_of_study or edu.to_date or edu.from_date):
                continue  # a stray word, not a qualification ("BITS Pilani" and typos stay)
            if _DEGREE_START_RE.match(name) and (m := re.search(re.escape(name) + r"[\s,|]+" + _INSTITUTE_PHRASE, text)):
                edu.degree = edu.degree or name
                edu.institute_name = name = m.group(1).strip()
        cut = _INSTITUTE_PLACE_RE.sub("", name)
        if cut != name and _INSTITUTE_WORD_RE.search(cut):
            edu.institute_name = name = cut
        # "Bachelor of Science in Systems and Network Administration Riga College of Network
        # Technology": the institute is what follows the field of study.
        field = (edu.field_of_study or "").strip()
        if name and field and _is_qualification(name) and field.lower() in name.lower():
            cut = name.lower().index(field.lower())
            rest = name[cut + len(field):].strip(" ,-–|")
            if _INSTITUTE_WORD_RE.search(rest):
                lead = re.sub(r"\s+(?:in|of)$", "", name[:cut].strip(), flags=re.IGNORECASE)
                if lead and len(lead) > len(edu.degree or ""):
                    edu.degree = lead
                edu.institute_name = name = rest
        # "Bachelor of Science in Computer Engineering" with no field: degree and field apart.
        degree = (edu.degree or "").strip()
        if degree and _HEADING_WORD_RE.fullmatch(degree):
            edu.degree = degree = None  # a section heading ("SKILLS") read as the degree
        if degree and _is_qualification(degree) and (m := re.match(r"^(.+?)\s+in\s+(.+)$", degree)):
            subject = m.group(2).strip()
            f = (edu.field_of_study or "").strip()
            if not f or f.lower() in subject.lower():
                # "Bachelor of Science in Computer Engineering": degree and field apart
                edu.degree, edu.field_of_study = m.group(1).strip(), subject
            elif f"{subject} {f}".lower() in text.lower():
                # a wrapped line: "Bachelor of Arts in Business and Information" / "Systems"
                edu.degree, edu.field_of_study = m.group(1).strip(), f"{subject} {f}"
        key = (_squash(name), _squash(edu.degree or ""), _squash(edu.field_of_study or ""))
        if any(key) and key in seen:
            continue
        seen.add(key)
        out.append(edu)
    ee.education = out


_GENERIC_CERT_WORDS = {"practitioner", "professional", "certified", "certificate", "certification", "track",
                       "associate", "specialist", "expert", "foundations", "fundamentals", "programme", "program"}


def _drop_fragment_certifications(profile: BONCProfileExtraction, text: str) -> None:
    """Pieces of a scrambled layout written as certificates: a lone generic word ("Practitioner"; "PMP" stays), a job
    title from the experience list, or a name built around an employer ("Professional Marrowgate")."""
    ee = profile.education_and_experience
    titles = {_squash(e.designation or "") for e in ee.experience} - {""}
    companies = [_squash(w) for e in ee.experience for w in (e.company_name or "").split() if len(w) > 4]
    companies += [_squash(re.findall(r"—\s*([A-Z][\w-]+)", ln)[0]) for ln in text.splitlines() if re.search(r"—\s*[A-Z][\w-]+", ln)]

    def fragment(name: str) -> bool:
        key = _squash(name)
        return (
            key in _GENERIC_CERT_WORDS
            or key in titles
            or (len(name.split()) <= 3 and any(c and c in key for c in companies))
        )

    ee.certifications = [c for c in ee.certifications if not (c.name and fragment(c.name))]


_YEAR_SPAN_RE = re.compile(r"\b((?:19|20)\d{2})\s*(?:-|–|—|to)\s*((?:19|20)\d{2}|present|current|pursuing)\b|\b((?:19|20)\d{2})\b", re.IGNORECASE)


def _degree_as_written(profile: BONCProfileExtraction, text: str) -> None:
    """The model's own wording of a degree ("Bachelor's Degree" for the resume's "BSc in Software
    Engineering"): when the degree is not in the text, the qualification written just before the
    school's name on its line is used."""
    for edu in profile.education_and_experience.education:
        degree, school = (edu.degree or "").strip(), (edu.institute_name or "").strip()
        if not degree or not school or degree.lower() in text.lower():
            continue
        m = re.search(r"([A-Z][\w.'’ ]{1,60}?)\s+" + re.escape(school), text)
        lead = m.group(1).strip() if m else ""
        lead = re.split(r"\s{2,}|[|,]", lead)[-1].strip()
        if lead and _is_qualification(lead):
            if (f := re.match(r"^(.+?)\s+in\s+(.+)$", lead)) and not edu.field_of_study:
                edu.degree, edu.field_of_study = f.group(1).strip(), f.group(2).strip()
            elif f:
                edu.degree = f.group(1).strip()
            else:
                edu.degree = lead


def _fill_education_years(profile: BONCProfileExtraction, text: str) -> None:
    """A passing year the model left empty, when the layout put it on a line of its own: the
    year (or the end of a "2015 - 2018" span) closest to the institute's line, within two lines.
    The closest entry gets a year first; an entry with two years equally close gets none."""
    ee = profile.education_and_experience
    lines = [ln for ln in text.splitlines() if ln.strip()]
    used = {m.group(0) for e in ee.education if e.to_date for m in re.finditer(r"(?:19|20)\d{2}", e.to_date)}
    offers = []  # (distance, entry index, year)
    for n, edu in enumerate(ee.education):
        name = (edu.institute_name or "").lower()
        if edu.to_date or edu.from_date or len(name) < 4:
            continue  # a start date: the range is handled with the other dates
        at = next((i for i, ln in enumerate(lines) if name in ln.lower()), None)
        if at is None:
            continue
        for dist in (0, 1, 2):
            ends = [m.group(2) or m.group(3)
                    for j in {at - dist, at + dist} if 0 <= j < len(lines)
                    for m in _YEAR_SPAN_RE.finditer(lines[j])]
            if ends:
                # "Present" (still studying) is flagged by _ground_ongoing, not written here.
                if len(ends) == 1 and ends[0].isdigit():
                    offers.append((dist, n, ends[0]))
                break
    for _, n, year in sorted(offers):
        edu = ee.education[n]
        if not edu.to_date and year not in used:
            edu.to_date = year
            used.add(year)


_SHORT_YEAR_RE = re.compile(
    r"^\s*((?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)\.?\s*['’`]\s*((?:19|20)?\d{2})\s*$", re.IGNORECASE
)


def _full_year(value: str | None) -> str | None:
    """"Jul'24" -> "Jul 2024": a two-digit year after an apostrophe (never in the future), and
    "Nov'2020" -> "Nov 2020"."""
    m = _SHORT_YEAR_RE.match(value or "")
    if not m:
        return value
    if len(m.group(2)) == 4:
        return f"{m.group(1)} {m.group(2)}"
    year = 2000 + int(m.group(2))
    return f"{m.group(1)} {year if year <= date.today().year + 1 else year - 100}"


_START_PARTS_RE = re.compile(r"^\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?[\s'’,-]*((?:19|20)\d{2})\s*$", re.IGNORECASE)
_START_NUMERIC_RE = re.compile(r"^\s*(\d{1,2})[/.-]((?:19|20)\d{2})\s*$")  # "05/2025"
_RANGE_END = (
    r"\s*(?:-|–|—|to|till)\s*(\d{1,2}[/.-](?:19|20)\d{2}\b"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*['’]?\s*(?:19|20)?\d{2}\b"
    r"|(?:19|20)\d{2}\b|present|current|currently|now|ongoing|today|till date|to date)"
)


def _fix_false_present(profile: BONCProfileExtraction, text: str) -> None:
    """The model writes "Present" for a job whose range in the resume has an end ("Jan 2023 -
    Jan 2026"). The written end is used when every range starting on that month in the job's own
    part of the resume (after its employer, before the next entry or a certificates list) ends
    the same way."""
    ee = profile.education_and_experience
    names = [e.company_name for e in ee.experience if e.company_name] + [e.institute_name for e in ee.education if e.institute_name]
    text_lower = text.lower()
    for job in ee.experience:
        if not job.company_name or not (job.currently_working_here or (job.to_date or "").strip().lower() in _ONGOING_ENDS):
            continue
        m = _START_PARTS_RE.match(_full_year(job.from_date) or "")
        num = _START_NUMERIC_RE.match(job.from_date or "")
        window = _entry_window(text_lower, job.company_name, [n for n in names if n.lower() != job.company_name.lower()])
        if not (m or num) or not window:
            continue
        window = window.split("certific")[0]
        if m:
            start = rf"\b{m.group(1).lower()}[a-z]*\.?[\s'’,-]*{m.group(2)}\b"
        else:  # "05/2025 – 06/2025"
            start = rf"(?<!\d)0?{int(num.group(1))}[/.-]{num.group(2)}\b"
        ends = {" ".join(e.group(1).split()) for e in re.finditer(start + _RANGE_END, window)}
        if len(ends) == 1 and (end := ends.pop()) not in _ONGOING_ENDS:
            job.to_date, job.currently_working_here = end.title(), False


def _clean_dates_and_order(profile: BONCProfileExtraction) -> None:
    """Dates like "Jul'24"; jobs newest first (the current one on top); and one job written twice
    (same employer and title, one date range inside the other: projects under one job)."""
    ee = profile.education_and_experience
    for e in ee.experience:
        e.from_date, e.to_date = _full_year(e.from_date), _full_year(e.to_date)
    for e in ee.education:
        e.from_date, e.to_date = _full_year(e.from_date), _full_year(e.to_date)

    def span(e) -> tuple[int, int]:
        start = _parse_ym(e.from_date, default_month=1) or 0
        end = 10**9 if (not e.to_date or e.currently_working_here) else (_parse_ym(e.to_date, default_month=12) or start)
        return start, max(start, end)  # an end before the start is a typo ("April'2024 - Feb'2024")

    kept: list = []
    for e in ee.experience:
        twin = next((k for k in kept if _squash(k.company_name or "") == _squash(e.company_name or "")
                     and _squash(k.designation or "") == _squash(e.designation or "")), None)
        if twin is not None and e.from_date and twin.from_date:
            (a0, a1), (b0, b1) = span(twin), span(e)
            if a0 <= b0 and b1 <= a1:
                continue  # inside the first one
            if b0 <= a0 and a1 <= b1:
                kept[kept.index(twin)] = e
                continue
        kept.append(e)
    # Newest first; a job without a readable start keeps its place behind the dated ones.
    ee.experience = sorted(kept, key=lambda e: (-span(e)[1] if span(e)[0] else 0, -span(e)[0]))


_GRADE_ONLY_RE = re.compile(
    r"(?:(?:[cdsy]?gpa|cpi|spi|ogpa|percentage|marks|grade|score|aggregate|division)\s*[-:–]?\s*)?"
    r"\d{1,3}(?:\.\d+)?\s*(?:%|/\s*\d{1,3}(?:\.\d+)?|cgpa|gpa|percent)?",
    re.IGNORECASE,
)


_EXPECTED_RE = re.compile(r"\b(?:expected|exp\.?|anticipated|pursuing|appearing|ongoing|till)\b", re.IGNORECASE)
_DEGREE_YEAR_RE = re.compile(r"\s*\(\s*((?:19|20)\d{2})\s*\)\s*$")


_PLACEHOLDER_RE = re.compile(r"(?:none|not|no)\s*(?:specified|mentioned|given|available|provided)|n/?a|nil|none|null|-+", re.IGNORECASE)


def _clean_education_rows(profile: BONCProfileExtraction, text: str) -> None:
    """The model's filler and slips in education rows: "None specified" as a value, a grade as the
    degree ("CGPA: 7.5"), and a row with no degree that only repeats another row's school or names
    the university on another row's line ("Panipat Institute…, Kurukshetra University")."""
    ee = profile.education_and_experience
    for item in [*ee.education, *ee.experience]:
        for attr in ("institute_name", "degree", "field_of_study", "location", "company_name", "designation"):
            value = getattr(item, attr, None)
            if isinstance(value, str) and _PLACEHOLDER_RE.fullmatch(value.strip(" .")):
                setattr(item, attr, None)
    for edu in ee.education:
        if edu.degree and _GRADE_ONLY_RE.fullmatch(edu.degree.strip()):
            edu.description = edu.description or edu.degree
            edu.degree = None
    lines = [ln.lower() for ln in text.splitlines()]
    kept = []
    for edu in ee.education:
        name = (edu.institute_name or "").lower()
        others = [o for o in ee.education if o is not edu and o.institute_name]
        if not edu.degree and not edu.field_of_study and name and others:
            twin = next((o for o in others if _squash(o.institute_name) == _squash(name) and o.degree), None)
            if twin is not None:  # a repeat of the row with the degree: its dates go there
                for attr in ("from_date", "to_date", "location", "description"):
                    if getattr(edu, attr) and not getattr(twin, attr):
                        setattr(twin, attr, getattr(edu, attr))
                continue
            if any(name in ln and o.institute_name.lower() in ln for o in others for ln in lines):
                continue  # the university a college on another row belongs to
        kept.append(edu)
    ee.education = kept


def _studying_until_a_later_year(profile: BONCProfileExtraction) -> None:
    """A passing year still to come ("B.Tech … 2028") means the candidate is still studying."""
    this_year = date.today().year
    for edu in profile.education_and_experience.education:
        year = _YEAR_RE.search(edu.to_date or "")
        if year and int(year.group(0)) > this_year:
            edu.currently_studying_here = True


def _clean_education_dates(profile: BONCProfileExtraction) -> None:
    """Education dates the model wrote in the wrong form:
    "Expected 2028" -> 2028, still studying; a grade as the date ("72.4%") -> the description;
    and the year written in the degree ("Class XII (2024)") -> the passing year."""
    this_year = date.today().year
    for edu in profile.education_and_experience.education:
        for attr in ("from_date", "to_date"):
            value = (getattr(edu, attr) or "").strip()
            if not value:
                continue
            year = _YEAR_RE.search(value)
            if year and _EXPECTED_RE.search(value):
                setattr(edu, attr, year.group(0))
                if attr == "to_date" and int(year.group(0)) >= this_year:
                    edu.currently_studying_here = True
            elif not year and _GRADE_ONLY_RE.fullmatch(value):
                setattr(edu, attr, None)  # a grade, not a date
                if not edu.description:
                    edu.description = value
        m = _DEGREE_YEAR_RE.search(edu.degree or "")
        if m and not edu.to_date:
            edu.degree, edu.to_date = edu.degree[: m.start()].strip(), m.group(1)


def _clean_education_places(profile: BONCProfileExtraction, text: str) -> None:
    """A location written as the school ("Vadodara, Gujarat") or as the field of study
    ("Chennai, Tamil nadu"), and an employer from the experience list written as a school."""
    ee = profile.education_and_experience
    employers = {_squash(e.company_name or "") for e in ee.experience} - {""}
    kept = []
    for edu in ee.education:
        if _GRADE_ONLY_RE.fullmatch((edu.institute_name or "").strip()):
            edu.institute_name = None  # a grade ("DGPA - 7.28") read as the school in a two-column layout
        name = edu.institute_name or ""
        if name and _squash(name) in employers and not _INSTITUTE_WORD_RE.search(name):
            continue  # an employer, not a school
        if name and not _INSTITUTE_WORD_RE.search(name) and "," in name:
            head = name.split(",")[0].strip()
            # "Vadodara, Gujarat" is a place; "GHSS Peringottukurisssi,Palakkad" is a school and its town.
            edu.institute_name = None if len(head.split()) < 2 else head
        f = edu.field_of_study or ""
        if f and "," in f and _looks_like_place(f, text):
            edu.field_of_study = None
        kept.append(edu)
    ee.education = kept


def _fix_repeated_name(profile: BONCProfileExtraction) -> None:
    """"M NIMISHA" / "NIMISHA": the last name repeated inside the first name."""
    b = profile.basic_details
    first, last = (b.first_name or "").split(), (b.last_name or "").strip()
    if len(first) > 1 and last and last.lower() in (w.lower() for w in first):
        rest = [w for w in first if w.lower() != last.lower()]
        if rest:
            b.first_name = " ".join(rest)


def _drop_doubled_middle_name(profile: BONCProfileExtraction, text: str) -> None:
    """Middle name = last name ("Tanvi Rao Rao" for "TANVI RAO"): drop the middle one, unless the
    resume itself writes it twice ("ANVI K K", initials)."""
    b = profile.basic_details
    middle, last = (b.middle_name or "").strip(), (b.last_name or "").strip()
    if not text.strip() or not middle or middle.lower() != last.lower():  # no text yet: a partial
        return
    m = re.escape(middle.rstrip("."))
    if not re.search(rf"(?i)(?<![\w]){m}\.?[\s.]+{m}\.?(?![\w])", text):
        b.middle_name = None


def _drop_last_name_copied_from_first(profile: BONCProfileExtraction, text: str) -> None:
    """Last name = first name ("Kavya Kavya" from a resume headed just "KAVYA"): the model copies
    the first name when the resume gives no surname. Leave the last name empty (the one from
    sign-up stays), unless the resume itself writes the name twice."""
    b = profile.basic_details
    first, last = (b.first_name or "").strip(), (b.last_name or "").strip()
    if not text.strip() or not last or first.lower() != last.lower():  # no text yet: a partial
        return
    f = re.escape(first.rstrip("."))
    # Twice on one line, as words: not the name line followed by "kavya.dev@..." below it.
    if re.search(rf"(?i)(?<![\w.@-]){f}\.?[ \t.]+{f}\.?(?![\w.@-])", text):
        return
    # The surname it found went to the middle name ("Kavya | Rao | Kavya"): its last word is the
    # last name. Left as a middle name, it would show twice next to the same surname from sign-up.
    middle = (b.middle_name or "").split()
    if middle:
        b.last_name, b.middle_name = middle[-1], " ".join(middle[:-1]) or None
        return
    # A two-word heading with the name in it ("RAO KAVYA" given as "Kavya | Kavya"): the model
    # took the surname for the first name. The heading has both, first name first.
    for words in _name_lines(text):
        if (len(words) == 2 and all(len(w.rstrip(".")) > 1 for w in words)
                and first.rstrip(".").lower() in (w.rstrip(".").lower() for w in words)
                and words[0].rstrip(".").lower() != words[1].rstrip(".").lower()):
            b.first_name, b.last_name = _display_case(words[0]), _display_case(words[1])
            return
    b.last_name = None


def ground_profile(
    profile: BONCProfileExtraction,
    resume_text: str,
    primary_phone: str | None = None,
    earlier_starts: list[str] | None = None,
    memory: FieldMemory | None = None,
) -> BONCProfileExtraction:
    """Correct names, links and ongoing flags in place using evidence from ``resume_text``, and
    clear the alternate phone number when it is the user's primary (registered) number.
    ``earlier_starts``: start dates of the older roles autofill left out (for total experience).
    ``memory``: the known skills, tools and industries (spelling, skill or tool, industry from
    the employers' names; see app.services.field_memory)."""
    _drop_primary_phone(profile, primary_phone)
    earlier_starts = [d for d in (_full_year(x) for x in earlier_starts or []) if d]
    if not resume_text:
        return profile
    _join_letter_spaced_name(profile, resume_text)
    _complete_cut_names(profile, resume_text)
    _ground_name(profile, resume_text)
    _fix_repeated_name(profile)
    _drop_doubled_middle_name(profile, resume_text)
    _drop_last_name_copied_from_first(profile, resume_text)
    _clean_alternate_phone(profile)
    _ground_phone_format(profile, resume_text)
    _ground_links(profile, resume_text)
    _ground_lists(profile, resume_text)
    _clean_education_entries(profile, resume_text)  # split "X in Y" first, so the rows read below match
    _fill_missing_education(profile, resume_text)
    _clean_education_entries(profile, resume_text)
    _degree_as_written(profile, resume_text)
    _clean_education_rows(profile, resume_text)
    _clean_education_dates(profile)
    _fill_education_years(profile, resume_text)
    _ground_type_as_title(profile)
    _ground_spelling(profile, resume_text)
    _repair_misplaced_companies(profile, resume_text)
    _ground_wrapped_companies(profile, resume_text)
    _fix_company_split_across_jobs(profile, resume_text)
    _ground_wrapped_companies(profile, resume_text)
    _complete_cut_company(profile, resume_text)
    _merge_split_jobs(profile)
    _replace_clients_with_employers(profile, resume_text)
    _drop_project_entries(profile, resume_text)
    _clean_experience_entries(profile, resume_text)
    _company_line_titles(profile, resume_text)
    _drop_fragment_certifications(profile, resume_text)
    _fix_false_present(profile, resume_text)
    _clean_dates_and_order(profile)
    _clean_education_places(profile, resume_text)
    ee = profile.education_and_experience
    all_names = [e.company_name for e in ee.experience if e.company_name]
    all_names += [e.institute_name for e in ee.education if e.institute_name]
    _ground_ongoing(ee.experience, "company_name", "currently_working_here", resume_text, all_names)
    _ground_ongoing(ee.education, "institute_name", "currently_studying_here", resume_text, all_names)
    _fix_false_studying(profile, resume_text, all_names)
    _studying_until_a_later_year(profile)
    _ground_entry_details(profile, resume_text, all_names)
    _ground_outcomes(profile, resume_text, all_names)
    _fill_role_text(profile, resume_text, all_names)
    _ground_profession(profile, resume_text)
    _ground_work_modes(profile, resume_text)
    _ground_address(profile, resume_text)
    _clean_address_levels(profile)
    _ground_job_profile(profile, resume_text, earlier_starts)
    if memory is not None:
        memory.apply(profile, resume_text)
    # Autofill stops at 6 secondary skills (after the section top-up and the tools move); the
    # user adds any others by hand.
    ee.skills.secondary = ee.skills.secondary[:AUTOFILL_MAX_SECONDARY_SKILLS]
    profile.job_profile.skills = ee.skills.model_copy(deep=True)
    profile.job_profile.tools = list(ee.tools)[:20]
    profile.job_profile.industry_clusters = list(ee.industry_clusters)[:3]
    profile.job_profile.sub_domains = list(ee.sub_domains)[:10]
    profile.job_profile.languages = [item.model_copy(deep=True) for item in ee.languages]
    profile.job_profile.certifications = [item.model_copy(deep=True) for item in ee.certifications]
    # Re-derive LinkedIn URL from grounded social_links so dropped/invented links don't survive.
    profile.job_profile.linkedin_url = next(
        (s.url for s in profile.networking.social_links if s.platform == "LinkedIn"), None
    )
    profile.job_profile.key_outcomes = []  # re-collect grounded role outcomes cleanly
    sync_job_profile(profile)
    return profile
