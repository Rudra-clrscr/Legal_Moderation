"""Field memory: the skills, tools and industries autofill knows, kept between resumes.

Autofill's small model finds a skill more reliably when it is told which known names a resume
contains. This module keeps those names and uses them twice for each resume:

* **Before the model** (``prompt_hint``, off by default: ``LEGAL_FIELD_MEMORY_PROMPT_HINT``):
  the known skills and tools that occur in the resume's text are listed in the prompt, as the
  resume spells them. With qwen3.5:2b this made skills+tools worse (F1 92.5% -> 78.6% on 20
  vision resumes): the model copied names from the list or stopped listing its own.
* **After the model** (``apply``, called by ``ground_profile``): known names get their usual
  spelling ("reactjs" -> "React"), a skill the memory knows as a tool moves to tools (and back),
  names admins blocked are removed, and the industry comes from the employers' names
  ("Bharat Petroleum" -> Energy & Utilities) when they say so.

Where the names come from (the design: Gemini's skills taxonomy, adapted to BONC):

* ``seed``: ``app/services/field_memory_seed.json``, a starting taxonomy by domain.
* ``bonc_taxonomy``: BONC's own lists (``CandidateTaxonomy``: Skill and Tool), read at each sync.
* ``user_edit``: what users change on the BONC profile page after autofill. Autofill records
  what it saved for each user (``record_autofill``); the sync (``sync_from_bonc``) compares it
  with the profile now. A name users added comes in as ``pending`` and turns ``active`` once a
  second user adds it (an admin can approve it sooner); kept and removed names are counted.
  Autofill's own output is never learned: only what users confirm.
* ``admin``: names admins add or edit (an admin's change is never overwritten by a sync).

Tables (SQLite at ``<data_dir>/field_memory.db``): ``skills_master`` (one row per skill or tool),
``skill_aliases`` (other spellings), ``industry_terms`` (employer-name words and employers ->
industry cluster), ``autofill_snapshots`` (what autofill saved per user) and ``meta``.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Literal

from pydantic import BaseModel, Field

from app.errors import LegalBotError
from app.profile_schemas import INDUSTRY_CLUSTER_OPTIONS, MAX_PRIMARY_SKILLS, MAX_TOOLS, SkillItem

if TYPE_CHECKING:  # pragma: no cover
    from app.profile_schemas import BONCProfileExtraction
    from app.services.sql_gateway import ProfileDbWriter

logger = logging.getLogger(__name__)

SEED_FILE = Path(__file__).resolve().with_name("field_memory_seed.json")

Kind = Literal["skill", "tool"]
Status = Literal["active", "pending", "blocked"]
Source = Literal["seed", "bonc_taxonomy", "user_edit", "admin"]
IndustryKind = Literal["keyword", "employer", "isic"]

MAX_HINT_TERMS = 30  # names listed in the prompt, in the order the resume shows them
ACTIVE_AFTER_USERS = 2  # a name users added is used once this many users added it
MIN_SKILLS_KEPT = MAX_PRIMARY_SKILLS  # skills never move to tools below this many
_MIN_KEY_CHARS = 3  # "R", "C", "Go", "AI": too short to find in text reliably (C#, C++ are fine)
_NOW = lambda: datetime.now(timezone.utc).replace(microsecond=0).isoformat()  # noqa: E731


class FieldMemoryError(LegalBotError):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def term_key(name: str) -> str:
    """How names are compared: case, spaces and punctuation ignored, but + and # kept
    ("Node.js" = "NodeJS" = "node js"; "C#" and "C++" stay apart)."""
    s = name.lower().replace("’", "'").replace("–", "-").replace("—", "-")
    return re.sub(r"[^a-z0-9+#]", "", s)


def _text_pattern(name: str) -> str:
    words = name.strip().split()
    return r"\s+".join(re.escape(w) for w in words)


_EDGE_L, _EDGE_R = r"(?<![A-Za-z0-9+#])", r"(?![A-Za-z0-9+#])"


# --------------------------------------------------------------------------------------------
# API models
# --------------------------------------------------------------------------------------------
class MemoryTerm(BaseModel):
    id: int
    name: str
    kind: Kind
    category: str | None = None  # Technical / Non-Technical / Domain
    domain: str | None = None
    status: Status
    source: Source
    locked: bool = False  # an admin set it: syncs leave it alone
    aliases: list[str] = Field(default_factory=list)
    users_added: int = 0  # users who added it on the profile page after autofill
    users_kept: int = 0  # users who kept it when they edited that list
    users_removed: int = 0  # users who removed it after autofill put it there
    updated_at: str | None = None


class MemoryTermInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Kind = "skill"
    category: str | None = Field(default=None, max_length=40)
    domain: str | None = Field(default=None, max_length=100)
    status: Status = "active"
    aliases: list[str] = Field(default_factory=list, max_length=30)


class MemoryTermUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    kind: Kind | None = None
    category: str | None = Field(default=None, max_length=40)
    domain: str | None = Field(default=None, max_length=100)
    status: Status | None = None
    aliases: list[str] | None = Field(default=None, max_length=30)


class IndustryTerm(BaseModel):
    id: int
    industry: str
    term: str
    kind: IndustryKind
    status: Status
    source: Source
    users: int = 0
    updated_at: str | None = None


class IndustryTermInput(BaseModel):
    industry: str
    term: str = Field(min_length=2, max_length=200)
    kind: Literal["keyword", "employer"] = "employer"
    status: Status = "active"


class IndustryTermUpdate(BaseModel):
    industry: str | None = None
    status: Status | None = None


class MemorySummary(BaseModel):
    terms: dict[str, int]  # by status
    by_kind: dict[str, int]
    by_source: dict[str, int]
    industry_terms: dict[str, int]
    users_tracked: int
    users_by_db: dict[str, int] = Field(default_factory=dict)  # staging / prod
    last_sync: dict[str, Any] | None = None
    seed_version: int | None = None
    prompt_hint: bool
    max_hint_terms: int = MAX_HINT_TERMS
    active_after_users: int = ACTIVE_AFTER_USERS


class MemorySyncReport(BaseModel):
    target: str = "staging"  # the BONC database read: staging or prod
    started_at: str
    seconds: float
    taxonomy_terms: int = 0  # CandidateTaxonomy rows read
    taxonomy_added: int = 0
    users_checked: int = 0
    users_changed: int = 0
    names_added: int = 0  # new pending names from user edits
    names_activated: int = 0
    names_kept: int = 0
    names_removed: int = 0
    employers_learned: int = 0
    error: str | None = None


class TermPage(BaseModel):
    total: int
    items: list[MemoryTerm]


# --------------------------------------------------------------------------------------------
# The index used per resume
# --------------------------------------------------------------------------------------------
@dataclass
class _Term:
    id: int
    name: str
    kind: str
    status: str


@dataclass
class MemoryIndex:
    by_key: dict[str, _Term] = field(default_factory=dict)  # name and alias keys
    finder_ci: re.Pattern[str] | None = None  # case-insensitive names
    finder_cs: re.Pattern[str] | None = None  # one-word everyday skills, written with a capital
    spelled: dict[str, int] = field(default_factory=dict)  # lower-cased text form -> term id
    terms: dict[int, _Term] = field(default_factory=dict)
    employers: dict[str, str] = field(default_factory=dict)  # employer key -> industry
    keywords: list[tuple[re.Pattern[str], str]] = field(default_factory=list)

    def find(self, text: str) -> list[tuple[_Term, str]]:
        """Known active names in ``text``, once each, in order: (term, as the text writes it)."""
        spans = sorted(
            ((m.start(), m.end()) for finder in (self.finder_ci, self.finder_cs) if finder is not None
             for m in finder.finditer(text)),
            key=lambda se: (se[0], -se[1]),
        )
        hits: list[tuple[_Term, str]] = []
        seen: set[int] = set()
        reach = -1
        for start, end in spans:
            if end <= reach:
                continue  # inside a longer name already found ("Sales" in "Fleet Card Sales")
            reach = max(reach, end)
            written = " ".join(text[start:end].split())
            term_id = self.spelled.get(written.lower())
            term = self.terms.get(term_id) if term_id is not None else None
            if term is None or term.id in seen or term.status != "active":
                continue
            seen.add(term.id)
            hits.append((term, written))
        return hits

    def employer_industry(self, company: str) -> str | None:
        """The industry an employer's name says ("Bharat Petroleum Corporation" -> Energy &
        Utilities): a known employer, else its words; nothing when the words disagree."""
        if not company:
            return None
        known = self.employers.get(term_key(company))
        if known:
            return known
        votes = Counter(industry for rx, industry in self.keywords if rx.search(company))
        if not votes:
            return None
        (top, n), *rest = votes.most_common()
        return None if rest and rest[0][1] == n else top


_EVERYDAY_WORD_RE = re.compile(r"[A-Za-z]+")


def _build_index(terms: list[_Term], aliases: list[tuple[int, str]], industry_rows: list[tuple[str, str, str]]) -> MemoryIndex:
    idx = MemoryIndex(terms={t.id: t for t in terms})
    forms: list[tuple[str, _Term]] = [(t.name, t) for t in terms] + [
        (a, idx.terms[tid]) for tid, a in aliases if tid in idx.terms
    ]
    ci, cs = [], []
    for written, term in forms:
        key = term_key(written)
        if key:
            idx.by_key.setdefault(key, term)
        if term.status != "active" or (len(key) < _MIN_KEY_CHARS and not re.search(r"[+#]", key)):
            continue
        idx.spelled.setdefault(" ".join(written.split()).lower(), term.id)
        # A one-word everyday skill ("Sales", "Leadership") counts only written with a capital,
        # as a skills list writes it, not inside a sentence ("sales of …") or a heading ("LEADERSHIP").
        if term.kind == "skill" and _EVERYDAY_WORD_RE.fullmatch(written):
            cs.append(re.escape(written[0].upper() + written[1:].lower()))
        else:
            ci.append(_text_pattern(written))
    by_len = lambda ps: sorted(set(ps), key=len, reverse=True)  # noqa: E731  (longest name first)
    if ci:
        idx.finder_ci = re.compile(_EDGE_L + "(?:" + "|".join(by_len(ci)) + ")" + _EDGE_R, re.IGNORECASE)
    if cs:
        idx.finder_cs = re.compile(_EDGE_L + "(?:" + "|".join(by_len(cs)) + ")" + _EDGE_R)
    for industry, term, kind in industry_rows:
        if kind == "employer":
            idx.employers[term_key(term)] = industry
        elif kind == "keyword":
            idx.keywords.append((re.compile(_EDGE_L + _text_pattern(term) + _EDGE_R, re.IGNORECASE), industry))
    return idx


# --------------------------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS skills_master (
    skill_id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'skill',
    category_type TEXT,
    domain TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT 'seed',
    locked INTEGER NOT NULL DEFAULT 0,
    users_added INTEGER NOT NULL DEFAULT 0,
    users_kept INTEGER NOT NULL DEFAULT 0,
    users_removed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_aliases (
    alias_id INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id INTEGER NOT NULL REFERENCES skills_master(skill_id) ON DELETE CASCADE,
    alias_name TEXT NOT NULL,
    alias_key TEXT NOT NULL UNIQUE,
    locale_code TEXT
);
CREATE TABLE IF NOT EXISTS industry_terms (
    term_id INTEGER PRIMARY KEY AUTOINCREMENT,
    industry TEXT NOT NULL,
    term TEXT NOT NULL,
    term_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT 'seed',
    locked INTEGER NOT NULL DEFAULT 0,
    users INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (term_key, kind)
);
CREATE TABLE IF NOT EXISTS autofill_snapshots (
    target TEXT NOT NULL DEFAULT 'staging',
    user_id TEXT NOT NULL,
    saved_at TEXT NOT NULL,
    skills TEXT NOT NULL,
    tools TEXT NOT NULL,
    industries TEXT NOT NULL,
    employer TEXT,
    PRIMARY KEY (target, user_id)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _names(entry: Any) -> tuple[str, list[str]]:
    if isinstance(entry, str):
        return entry, []
    return entry[0], list(entry[1:])


def _split_list(value: Any) -> list[str]:
    """A list column as BONC stores it ("SAP, Ariba, Tally"), or a list."""
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    return [s.strip() for s in items if s and str(s).strip()]


class FieldMemory:
    """The memory, in SQLite. Thread-safe; the per-resume index is rebuilt only after a change."""

    def __init__(self, path: Path | None, *, prompt_hint: bool = False, seed_file: Path | None = SEED_FILE) -> None:
        self._path = path
        self.prompt_hint_enabled = prompt_hint
        self._lock = threading.RLock()
        self._index: MemoryIndex | None = None
        self.last_sync: MemorySyncReport | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path) if path else ":memory:", check_same_thread=False)
        self._db.execute("PRAGMA foreign_keys = ON")
        if path is not None:
            self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(_SCHEMA)
        self._migrate()
        if seed_file is not None and seed_file.exists():
            self._load_seed(seed_file)

    def _migrate(self) -> None:
        """Snapshots kept per database (staging, prod) since the production endpoints: an older
        file has one per user, all staging."""
        cols = [r[1] for r in self._db.execute("PRAGMA table_info(autofill_snapshots)")]
        if "target" in cols:
            return
        with self._lock, self._db:
            self._db.execute("ALTER TABLE autofill_snapshots RENAME TO autofill_snapshots_old")
            self._db.executescript(_SCHEMA)
            self._db.execute(
                "INSERT INTO autofill_snapshots(target, user_id, saved_at, skills, tools, industries, employer) "
                "SELECT 'staging', user_id, saved_at, skills, tools, industries, employer FROM autofill_snapshots_old"
            )
            self._db.execute("DROP TABLE autofill_snapshots_old")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- seed -------------------------------------------------------------------------------
    def _load_seed(self, seed_file: Path) -> None:
        seed = json.loads(seed_file.read_text(encoding="utf-8"))
        version = int(seed.get("version", 1))
        with self._lock, self._db:
            row = self._db.execute("SELECT value FROM meta WHERE key = 'seed_version'").fetchone()
            if row is not None and int(row[0]) >= version:
                return
            for group in seed.get("terms", []):
                for entry in group["names"]:
                    name, aliases = _names(entry)
                    self._upsert_term(
                        name, group["kind"], source="seed", status="active",
                        category=group.get("category"), domain=group.get("domain"), aliases=aliases,
                    )
            for industry, spec in seed.get("industries", {}).items():
                for word in spec.get("keywords", []):
                    self._upsert_industry(industry, word, "keyword", source="seed", status="active")
                for section in spec.get("isic", []):
                    self._upsert_industry(industry, section, "isic", source="seed", status="active")
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES('seed_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(version),)
            )
        self._index = None

    # -- low-level writes (call with the lock held, inside a transaction) -------------------
    def _term_id(self, name: str) -> int | None:
        key = term_key(name)
        row = self._db.execute("SELECT skill_id FROM skills_master WHERE name_key = ?", (key,)).fetchone()
        if row:
            return int(row[0])
        row = self._db.execute("SELECT skill_id FROM skill_aliases WHERE alias_key = ?", (key,)).fetchone()
        return int(row[0]) if row else None

    def _upsert_term(
        self,
        name: str,
        kind: str,
        *,
        source: str,
        status: str,
        category: str | None = None,
        domain: str | None = None,
        aliases: Iterable[str] = (),
    ) -> tuple[int, bool]:
        """(term id, created). An existing name keeps its admin's settings; BONC's list sets the
        kind of names that came from the seed or from users."""
        now = _NOW()
        existing = self._term_id(name)
        if existing is None:
            cur = self._db.execute(
                "INSERT INTO skills_master(canonical_name, name_key, kind, category_type, domain, status, source, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (name.strip(), term_key(name), kind, category, domain, status, source, now, now),
            )
            term_id, created = int(cur.lastrowid), True
        else:
            term_id, created = existing, False
            if source == "bonc_taxonomy":
                self._db.execute(
                    "UPDATE skills_master SET kind = ?, status = CASE WHEN status = 'pending' THEN 'active' ELSE status END, "
                    "updated_at = ? WHERE skill_id = ? AND locked = 0 AND source IN ('seed', 'user_edit', 'bonc_taxonomy')",
                    (kind, now, term_id),
                )
        for alias in aliases:
            self._add_alias(term_id, alias)
        return term_id, created

    def _add_alias(self, term_id: int, alias: str) -> None:
        key = term_key(alias)
        if key and self._term_id(alias) is None:
            self._db.execute(
                "INSERT INTO skill_aliases(skill_id, alias_name, alias_key) VALUES (?,?,?)", (term_id, alias.strip(), key)
            )

    def _upsert_industry(self, industry: str, term: str, kind: str, *, source: str, status: str) -> tuple[int, bool]:
        now, key = _NOW(), term_key(term)
        row = self._db.execute("SELECT term_id FROM industry_terms WHERE term_key = ? AND kind = ?", (key, kind)).fetchone()
        if row:
            return int(row[0]), False
        cur = self._db.execute(
            "INSERT INTO industry_terms(industry, term, term_key, kind, status, source, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (industry, term.strip(), key, kind, status, source, now, now),
        )
        return int(cur.lastrowid), True

    # -- the per-resume index -------------------------------------------------------------
    def index(self) -> MemoryIndex:
        with self._lock:
            if self._index is None:
                terms = [
                    _Term(int(r[0]), r[1], r[2], r[3])
                    for r in self._db.execute("SELECT skill_id, canonical_name, kind, status FROM skills_master")
                ]
                aliases = [(int(r[0]), r[1]) for r in self._db.execute("SELECT skill_id, alias_name FROM skill_aliases")]
                industry = [
                    (r[0], r[1], r[2])
                    for r in self._db.execute("SELECT industry, term, kind FROM industry_terms WHERE status = 'active'")
                ]
                self._index = _build_index(terms, aliases, industry)
            return self._index

    def prompt_hint(self, resume_text: str) -> str | None:
        """The prompt's list of known names this resume contains, or None."""
        if not self.prompt_hint_enabled or not resume_text:
            return None
        found = self.index().find(resume_text)
        # "Sales" adds nothing next to "B2B Sales Management", nor "SAP" next to "SAP S/4HANA".
        keys = [term_key(w) for _, w in found]
        found = [f for f, k in zip(found, keys) if not any(k != o and k in o for o in keys)][:MAX_HINT_TERMS]
        skills = [w for t, w in found if t.kind == "skill"]
        tools = [w for t, w in found if t.kind == "tool"]
        if not skills and not tools:
            return None
        lines = [
            "Known names this resume contains (from BONC's skills list). List one only where the resume shows "
            "it as the candidate's own skill or tool, spelled as in the resume; they are not the only ones:"
        ]
        if skills:
            lines.append("- skills: " + ", ".join(skills))
        if tools:
            lines.append("- tools: " + ", ".join(tools))
        return "\n".join(lines)

    def apply(self, profile: "BONCProfileExtraction", resume_text: str) -> None:
        """The after-model check (see the module notes). Changes ``profile`` in place."""
        idx = self.index()
        ee = profile.education_and_experience

        def known(name: str) -> _Term | None:
            return idx.by_key.get(term_key(name))

        def spelled(name: str) -> str:
            # The memory's capitals when it is the very same name ("sql server" -> "SQL Server").
            # Another spelling stays as the resume writes it ("Excel" is not renamed "Microsoft
            # Excel"): autofill fills what the resume says; spellings only help recognise a name.
            term = known(name)
            ok = term is not None and term.status == "active" and term_key(term.name) == term_key(name)
            return term.name if ok else name  # type: ignore[union-attr]

        tools: list[str] = []
        moved_to_skills: list[str] = []
        for tool in ee.tools:
            term = known(tool)
            if term is not None and term.status == "blocked":
                continue
            if term is not None and term.status == "active" and term.kind == "skill":
                moved_to_skills.append(spelled(tool))
                continue
            tools.append(spelled(tool))
        ranked = [(item, known(item.name)) for item in [*ee.skills.primary, *ee.skills.secondary]]
        ranked = [(item, term) for item, term in ranked if not (term is not None and term.status == "blocked")]
        # A skill the memory knows as a tool moves to tools, lowest-ranked first, while at least
        # MIN_SKILLS_KEPT skills stay: a developer's "Python, Java, SQL" must not empty Primary skills.
        as_tools = [n for n, (_, term) in enumerate(ranked) if term is not None and term.status == "active" and term.kind == "tool"]
        coming = {term_key(n) for n in moved_to_skills} - {term_key(i.name) for i, _ in ranked}
        moving = set(as_tools[::-1][: max(0, len(ranked) + len(coming) - MIN_SKILLS_KEPT)])
        kept: list[SkillItem] = []
        for n, (item, term) in enumerate(ranked):
            if n in moving and term is not None:
                tools.append(spelled(item.name))
            else:
                kept.append(item.model_copy(update={"name": spelled(item.name)}))
        taken = {term_key(s.name) for s in kept}
        for name in moved_to_skills:
            if term_key(name) not in taken:
                kept.append(SkillItem(name=name))
                taken.add(term_key(name))
        # The top MAX_PRIMARY_SKILLS fill Primary skills, as autofill ranks them.
        ee.skills.primary, ee.skills.secondary = kept[:MAX_PRIMARY_SKILLS], kept[MAX_PRIMARY_SKILLS:]
        ee.tools = list(dict.fromkeys(tools))[:MAX_TOOLS]

        # Industry from the employers' names, when every employer's name says one; with an
        # employer whose name says nothing, the model's choice stays after the named ones.
        employers = [e.company_name for e in ee.experience if e.company_name]
        if employers:
            named = [idx.employer_industry(c) for c in employers]
            said = list(dict.fromkeys(i for i in named if i))
            if said:
                keep = [] if all(named) else [c for c in ee.industry_clusters if c not in said]
                ee.industry_clusters = [*said, *keep][:3]

    # -- learning ------------------------------------------------------------------------
    def record_autofill(self, user_id: str, profile: "BONCProfileExtraction", target: str = "staging") -> None:
        """What autofill saved for ``user_id`` in the ``target`` database (staging or prod): the sync
        compares that database's profile with it later."""
        jp = profile.job_profile
        skills = [s.name for s in [*jp.skills.primary, *jp.skills.secondary]]
        employer = next((e.company_name for e in profile.education_and_experience.experience if e.company_name), None)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO autofill_snapshots(target, user_id, saved_at, skills, tools, industries, employer) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(target, user_id) DO UPDATE SET saved_at = excluded.saved_at, "
                "skills = excluded.skills, tools = excluded.tools, industries = excluded.industries, employer = excluded.employer",
                (target, user_id.lower(), _NOW(), json.dumps(skills), json.dumps(list(jp.tools)),
                 json.dumps(list(jp.industry_clusters)), employer),
            )

    def sync_from_bonc(self, writer: "ProfileDbWriter", *, target: str = "staging", max_users: int = 2000) -> MemorySyncReport:
        """Read BONC's lists and what users changed since autofill in the ``target`` database (read
        only), and learn from them."""
        t0 = datetime.now(timezone.utc)
        report = MemorySyncReport(started_at=t0.replace(microsecond=0).isoformat(), seconds=0.0, target=target)
        try:
            conn, dialect = writer.connect_for_read()
        except Exception as exc:  # not configured, or unreachable
            report.error = f"{type(exc).__name__}: {exc}"
            self.last_sync = report
            return report
        q = (lambda sql: sql.replace("%s", "?")) if dialect == "sqlite" else (lambda sql: sql)
        try:
            cur = conn.cursor()
            try:
                cur.execute("SELECT Type, Name FROM CandidateTaxonomy WHERE IsActive = 1 AND Type IN ('Skill', 'Tool')")
                taxonomy = [(str(t), str(n).strip()) for t, n in cur.fetchall() if n and str(n).strip()]
            except Exception as exc:  # the table may not exist in a test database
                logger.info("Field memory sync: CandidateTaxonomy not read (%s)", exc)
                taxonomy = []
            with self._lock, self._db:
                report.taxonomy_terms = len(taxonomy)
                for kind, name in taxonomy:
                    _, created = self._upsert_term(name, "tool" if kind.lower() == "tool" else "skill",
                                                   source="bonc_taxonomy", status="active", category="BONC")
                    report.taxonomy_added += created
                snaps = self._db.execute(
                    "SELECT user_id, skills, tools, industries, employer FROM autofill_snapshots WHERE target = ? "
                    "ORDER BY saved_at DESC LIMIT ?",
                    (target, max_users),
                ).fetchall()
            for user_id, skills_js, tools_js, industries_js, employer in snaps:
                cur.execute(q("SELECT Tools, IndustryClusters FROM CandidateProfiles WHERE UserId = %s"), (user_id,))
                row = cur.fetchone()
                if row is None:
                    continue
                cur.execute(q("SELECT Name FROM CandidateSkills WHERE UserId = %s"), (user_id,))
                now_skills = [str(r[0]) for r in cur.fetchall() if r[0]]
                report.users_checked += 1
                self._learn_user(
                    report, target, user_id, employer,
                    before={"skill": json.loads(skills_js), "tool": json.loads(tools_js), "industry": json.loads(industries_js)},
                    after={"skill": now_skills, "tool": _split_list(row[0]), "industry": _split_list(row[1])},
                )
        except Exception as exc:
            logger.warning("Field memory sync failed", exc_info=True)
            report.error = f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()
            self._index = None
        report.seconds = round((datetime.now(timezone.utc) - t0).total_seconds(), 2)
        self.last_sync = report
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES('last_sync', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (report.model_dump_json(),),
            )
        return report

    def _learn_user(self, report: MemorySyncReport, target: str, user_id: str, employer: str | None,
                    before: dict[str, list[str]], after: dict[str, list[str]]) -> None:
        changed = False
        with self._lock, self._db:
            for kind in ("skill", "tool"):
                b = {term_key(n): n for n in before[kind]}
                a = {term_key(n): n for n in after[kind]}
                if b.keys() == a.keys():
                    continue
                changed = True
                for key in a.keys() - b.keys():  # the user added it
                    name = a[key]
                    term_id, created = self._upsert_term(name, kind, source="user_edit", status="pending", category="User")
                    self._db.execute(
                        "UPDATE skills_master SET users_added = users_added + 1, updated_at = ? WHERE skill_id = ?", (_NOW(), term_id)
                    )
                    report.names_added += created
                    activated = self._db.execute(
                        "UPDATE skills_master SET status = 'active' WHERE skill_id = ? AND status = 'pending' AND locked = 0 "
                        "AND users_added >= ?", (term_id, ACTIVE_AFTER_USERS),
                    ).rowcount
                    report.names_activated += activated
                for key in b.keys() & a.keys():  # kept while editing this list
                    if (term_id := self._term_id(b[key])) is not None:
                        self._db.execute("UPDATE skills_master SET users_kept = users_kept + 1 WHERE skill_id = ?", (term_id,))
                        report.names_kept += 1
                for key in b.keys() - a.keys():  # autofill put it there; the user took it out
                    if (term_id := self._term_id(b[key])) is not None:
                        self._db.execute(
                            "UPDATE skills_master SET users_removed = users_removed + 1 WHERE skill_id = ?", (term_id,)
                        )
                    report.names_removed += 1
            added_industries = [i for i in after["industry"] if i not in before["industry"] and i in INDUSTRY_CLUSTER_OPTIONS]
            if added_industries:
                changed = True
                if employer:  # the industry the user gave goes with their latest employer
                    term_id, created = self._upsert_industry(added_industries[0], employer, "employer",
                                                             source="user_edit", status="pending")
                    self._db.execute("UPDATE industry_terms SET users = users + 1, updated_at = ? WHERE term_id = ?",
                                     (_NOW(), term_id))
                    report.employers_learned += created
            if changed:
                report.users_changed += 1
                # Learned once: the next sync counts only newer edits.
                self._db.execute(
                    "UPDATE autofill_snapshots SET skills = ?, tools = ?, industries = ? WHERE target = ? AND user_id = ?",
                    (json.dumps(after["skill"]), json.dumps(after["tool"]), json.dumps(after["industry"]), target, user_id),
                )

    # -- admin --------------------------------------------------------------------------
    def summary(self) -> MemorySummary:
        with self._lock:
            count = lambda sql: {str(k): int(v) for k, v in self._db.execute(sql).fetchall()}  # noqa: E731
            meta = dict(self._db.execute("SELECT key, value FROM meta").fetchall())
            last = self.last_sync.model_dump() if self.last_sync else (json.loads(meta["last_sync"]) if "last_sync" in meta else None)
            return MemorySummary(
                terms=count("SELECT status, COUNT(*) FROM skills_master GROUP BY status"),
                by_kind=count("SELECT kind, COUNT(*) FROM skills_master GROUP BY kind"),
                by_source=count("SELECT source, COUNT(*) FROM skills_master GROUP BY source"),
                industry_terms=count("SELECT kind, COUNT(*) FROM industry_terms GROUP BY kind"),
                users_tracked=int(self._db.execute("SELECT COUNT(*) FROM autofill_snapshots").fetchone()[0]),
                users_by_db=count("SELECT target, COUNT(*) FROM autofill_snapshots GROUP BY target"),
                last_sync=last,
                seed_version=int(meta["seed_version"]) if "seed_version" in meta else None,
                prompt_hint=self.prompt_hint_enabled,
            )

    def _term_out(self, row: tuple) -> MemoryTerm:
        aliases = [r[0] for r in self._db.execute(
            "SELECT alias_name FROM skill_aliases WHERE skill_id = ? ORDER BY alias_id", (row[0],))]
        return MemoryTerm(
            id=row[0], name=row[1], kind=row[2], category=row[3], domain=row[4], status=row[5], source=row[6],
            locked=bool(row[7]), users_added=row[8], users_kept=row[9], users_removed=row[10], updated_at=row[11],
            aliases=aliases,
        )

    _TERM_COLS = ("skill_id, canonical_name, kind, category_type, domain, status, source, locked, "
                  "users_added, users_kept, users_removed, updated_at")

    def list_terms(self, *, query: str | None = None, kind: str | None = None, status: str | None = None,
                   source: str | None = None, limit: int = 100, offset: int = 0) -> TermPage:
        where, params = [], []
        if query:
            where.append("(m.name_key LIKE ? OR m.skill_id IN (SELECT skill_id FROM skill_aliases WHERE alias_key LIKE ?))")
            params += [f"%{term_key(query)}%"] * 2
        for col, val in (("kind", kind), ("status", status), ("source", source)):
            if val:
                where.append(f"m.{col} = ?")
                params.append(val)
        sql_where = (" WHERE " + " AND ".join(where)) if where else ""
        cols = ", ".join(f"m.{c.strip()}" for c in self._TERM_COLS.split(","))
        with self._lock:
            total = int(self._db.execute(f"SELECT COUNT(*) FROM skills_master m{sql_where}", params).fetchone()[0])
            rows = self._db.execute(
                f"SELECT {cols} FROM skills_master m{sql_where} "
                "ORDER BY CASE m.status WHEN 'pending' THEN 0 ELSE 1 END, m.users_removed DESC, m.canonical_name COLLATE NOCASE "
                "LIMIT ? OFFSET ?",
                [*params, max(1, min(int(limit), 500)), max(0, int(offset))],
            ).fetchall()
            return TermPage(total=total, items=[self._term_out(r) for r in rows])

    def get_term(self, term_id: int) -> MemoryTerm:
        with self._lock:
            row = self._db.execute(f"SELECT {self._TERM_COLS} FROM skills_master WHERE skill_id = ?", (term_id,)).fetchone()
            if row is None:
                raise FieldMemoryError("TERM_NOT_FOUND", f"No memory name with id {term_id}.", 404)
            return self._term_out(row)

    def add_term(self, body: MemoryTermInput) -> MemoryTerm:
        with self._lock, self._db:
            if self._term_id(body.name) is not None:
                raise FieldMemoryError("TERM_EXISTS", f"'{body.name}' is already in the memory (or is another name's spelling).", 409)
            term_id, _ = self._upsert_term(body.name, body.kind, source="admin", status=body.status,
                                           category=body.category, domain=body.domain)
            self._db.execute("UPDATE skills_master SET locked = 1 WHERE skill_id = ?", (term_id,))
            self._set_aliases(term_id, body.aliases)
        self._index = None
        return self.get_term(term_id)

    def _set_aliases(self, term_id: int, aliases: list[str]) -> None:
        self._db.execute("DELETE FROM skill_aliases WHERE skill_id = ?", (term_id,))
        for alias in aliases:
            owner = self._term_id(alias)
            if owner is not None and owner != term_id:
                raise FieldMemoryError("ALIAS_TAKEN", f"'{alias}' already belongs to another name.", 409)
            if term_key(alias) and owner is None:
                self._add_alias(term_id, alias)

    def update_term(self, term_id: int, body: MemoryTermUpdate) -> MemoryTerm:
        current = self.get_term(term_id)
        with self._lock, self._db:
            name = body.name if body.name is not None else current.name
            if body.name is not None and term_key(body.name) != term_key(current.name):
                owner = self._term_id(body.name)
                if owner is not None and owner != term_id:
                    raise FieldMemoryError("TERM_EXISTS", f"'{body.name}' is already in the memory.", 409)
            self._db.execute(
                "UPDATE skills_master SET canonical_name = ?, name_key = ?, kind = ?, category_type = ?, domain = ?, "
                "status = ?, locked = 1, updated_at = ? WHERE skill_id = ?",
                (name.strip(), term_key(name), body.kind or current.kind,
                 body.category if body.category is not None else current.category,
                 body.domain if body.domain is not None else current.domain,
                 body.status or current.status, _NOW(), term_id),
            )
            if body.aliases is not None:
                self._set_aliases(term_id, body.aliases)
        self._index = None
        return self.get_term(term_id)

    def list_industry_terms(self, *, industry: str | None = None, kind: str | None = None,
                            status: str | None = None, query: str | None = None) -> list[IndustryTerm]:
        where, params = [], []
        for col, val in (("industry", industry), ("kind", kind), ("status", status)):
            if val:
                where.append(f"{col} = ?")
                params.append(val)
        if query:
            where.append("term_key LIKE ?")
            params.append(f"%{term_key(query)}%")
        sql_where = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            rows = self._db.execute(
                "SELECT term_id, industry, term, kind, status, source, users, updated_at FROM industry_terms"
                f"{sql_where} ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, industry, term",
                params,
            ).fetchall()
        return [IndustryTerm(id=r[0], industry=r[1], term=r[2], kind=r[3], status=r[4], source=r[5], users=r[6],
                             updated_at=r[7]) for r in rows]

    def _check_industry(self, industry: str) -> None:
        if industry not in INDUSTRY_CLUSTER_OPTIONS:
            raise FieldMemoryError("UNKNOWN_INDUSTRY", f"'{industry}' is not one of the industry clusters: "
                                   + ", ".join(INDUSTRY_CLUSTER_OPTIONS))

    def add_industry_term(self, body: IndustryTermInput) -> IndustryTerm:
        self._check_industry(body.industry)
        with self._lock, self._db:
            term_id, created = self._upsert_industry(body.industry, body.term, body.kind, source="admin", status=body.status)
            if not created:
                raise FieldMemoryError("TERM_EXISTS", f"'{body.term}' is already mapped to an industry.", 409)
            self._db.execute("UPDATE industry_terms SET locked = 1 WHERE term_id = ?", (term_id,))
        self._index = None
        return next(t for t in self.list_industry_terms() if t.id == term_id)

    def update_industry_term(self, term_id: int, body: IndustryTermUpdate) -> IndustryTerm:
        if body.industry is not None:
            self._check_industry(body.industry)
        with self._lock, self._db:
            n = self._db.execute(
                "UPDATE industry_terms SET industry = COALESCE(?, industry), status = COALESCE(?, status), locked = 1, "
                "updated_at = ? WHERE term_id = ?", (body.industry, body.status, _NOW(), term_id),
            ).rowcount
        if not n:
            raise FieldMemoryError("TERM_NOT_FOUND", f"No industry term with id {term_id}.", 404)
        self._index = None
        return next(t for t in self.list_industry_terms() if t.id == term_id)
