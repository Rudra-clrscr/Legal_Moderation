"""Admin-controlled layout of the resume autofill fields.

An admin can rename fields, move them to another tab, turn them off, give the model an extra
instruction per field, and add new fields the model fills from the resume, all without a code
change. The config lives in ``<data_dir>/profile_fields.json``.

How it fits the extraction pipeline:

* The model and the grounding code always work in the canonical shape (``BONCProfileExtraction``).
  Renaming or moving a field never touches the model: the result is re-shaped afterwards by
  ``apply_layout``. A field that is turned off is left out of the result; the model still reads the
  resume the same way, so fields derived from it (e.g. the current company from Experience) stay correct.
* Admin hints and custom fields are added to the model's prompt (``prompt_additions``) and to the
  JSON schema the model is held to (``custom_output_schema``). With no hints and no custom fields
  the prompt is exactly the default one, so the tuned behaviour is unchanged.
* Built-in fields are read from ``BONCProfileExtraction`` itself, so a field added to the schema in
  code appears here automatically (enabled, at the end of its section's tab).
* The default layout follows the BONC profile page: Basic Details, Networking, Work & Details
  (Education & Experience plus Job Profile) and Career Preferences. ``?layout=canonical`` on the
  extract endpoints returns the fixed ``BONCProfileExtraction`` shape instead.
"""

from __future__ import annotations

import copy
import inspect
import json
import logging
import os
import re
import threading
import types
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel, Field, ValidationError

from app.errors import LegalBotError
from app.profile_schemas import BONCProfileExtraction

logger = logging.getLogger(__name__)

# --- Types ------------------------------------------------------------------------------------
# Built-in fields: text, number, boolean, select, list, multiselect, group_list (a list of entries
# such as education), object. Custom fields: the first seven of CUSTOM_TYPES.
CUSTOM_TYPES = ("text", "number", "date", "boolean", "select", "multiselect", "list")
FieldType = Literal["text", "number", "date", "boolean", "select", "multiselect", "list", "group_list", "object"]

MAX_CUSTOM_FIELDS = 30
MAX_TABS = 20
MAX_OPTIONS = 50
MAX_HINT_CHARS = 500
CUSTOM_PREFIX = "custom."
PROMPT_CUSTOM_KEY = "custom_fields"

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,59}(?:\.[a-z][a-z0-9_]{0,59}){0,3}$")
_RESERVED_TAB_IDS = {"profile_image"}

# Default tabs, as on the BONC profile page. Education & Experience and Job Profile share the
# "Work & Details" tab.
DEFAULT_TABS = (
    ("basic_details", "Basic Details"),
    ("networking", "Networking"),
    ("work_details", "Work & Details"),
    ("career_preferences", "Career Preferences"),
)
SECTION_TAB = {
    "basic_details": "basic_details",
    "networking": "networking",
    "education_and_experience": "work_details",
    "job_profile": "work_details",
    "career_preferences": "career_preferences",
}

# Default key and label of each built-in field, in display order (the BONC page's order). A field
# that is not listed (added to the schema later) goes at the end of its section's tab.
_EE, _JP = "education_and_experience.", "job_profile."
_DEFAULT_FIELDS: tuple[tuple[str, str, str], ...] = (
    # (field ID, key in its tab, label)
    ("basic_details.first_name", "first_name", "First Name"),
    ("basic_details.middle_name", "middle_name", "Middle Name"),
    ("basic_details.last_name", "last_name", "Last Name"),
    ("basic_details.alternate_phone_number", "alternate_phone_number", "Alternate Phone Number"),
    ("basic_details.gender", "gender", "Gender"),
    ("basic_details.primary_address.house_flat_building", "primary_address.house_flat_building", "Primary Address · House / Flat / Building"),
    ("basic_details.primary_address.street_area_locality", "primary_address.street_area_locality", "Primary Address · Street / Area / Locality"),
    ("basic_details.primary_address.landmark", "primary_address.landmark", "Primary Address · Landmark"),
    ("basic_details.primary_address.country", "primary_address.country", "Primary Address · Country"),
    ("basic_details.primary_address.state", "primary_address.state", "Primary Address · State"),
    ("basic_details.primary_address.city", "primary_address.city", "Primary Address · City"),
    ("basic_details.primary_address.pincode", "primary_address.pincode", "Primary Address · Pincode"),
    ("basic_details.additional_addresses", "additional_addresses", "Additional Addresses"),
    ("networking.profession", "profession", "Profession"),
    ("networking.location", "location", "Location"),
    ("networking.date_of_birth", "date_of_birth", "Date of Birth"),
    ("networking.tag_line", "tag_line", "Tag Line"),
    ("networking.about", "about", "About"),
    ("networking.social_links", "social_links", "Social Links"),
    ("networking.visibility.about", "visibility.about", "Profile Visibility · About / Description"),
    ("networking.visibility.location", "visibility.location", "Profile Visibility · Location"),
    ("networking.visibility.profession", "visibility.profession", "Profile Visibility · Profession"),
    ("networking.visibility.social_links", "visibility.social_links", "Profile Visibility · Social Links"),
    ("networking.visibility.education", "visibility.education", "Profile Visibility · Education"),
    ("networking.visibility.experience", "visibility.experience", "Profile Visibility · Experience"),
    ("networking.visibility.contact_number", "visibility.contact_number", "Profile Visibility · Contact Number"),
    ("networking.visibility.email", "visibility.email", "Profile Visibility · Email"),
    ("networking.visibility.date_of_birth", "visibility.date_of_birth", "Profile Visibility · Date of Birth"),
    # Work & Details, in the order of its side menu.
    (_JP + "resume_file_name", "resume_file_name", "Resume"),
    (_EE + "experience", "experience", "Experience"),
    (_EE + "education", "education", "Education"),
    (_EE + "skills.primary", "skills.primary", "Primary skills"),
    (_EE + "skills.secondary", "skills.secondary", "Secondary skills"),
    (_JP + "target_roles", "target_roles", "Roles & focus · Target roles"),
    (_EE + "tools", "tools", "Roles & focus · Tools & platforms"),
    (_JP + "preferred_locations", "preferred_locations", "Roles & focus · Preferred locations"),
    (_EE + "sub_domains", "sub_domains", "Roles & focus · Sub-domains"),
    (_EE + "industry_clusters", "industry_clusters", "Roles & focus · Industry clusters"),
    (_JP + "work_modes", "work_modes", "Roles & focus · Work modes"),
    (_JP + "country", "country", "Availability · Country"),
    (_JP + "state", "state", "Availability · State"),
    (_JP + "city", "city", "Availability · City"),
    (_JP + "open_to_relocation", "open_to_relocation", "Availability · Open to relocation"),
    (_JP + "join_immediately", "join_immediately", "Availability · I can join immediately"),
    (_JP + "serving_notice_period", "serving_notice_period", "Availability · Serving notice period"),
    (_JP + "notice_period_value", "notice_period_value", "Availability · Notice period"),
    (_JP + "notice_period_unit", "notice_period_unit", "Availability · Notice period unit"),
    (_JP + "is_fresher", "is_fresher", "Availability · I'm a fresher"),
    (_JP + "current_salary_amount", "current_salary_amount", "Availability · Current salary"),
    (_JP + "current_salary_unit", "current_salary_unit", "Availability · Current salary unit"),
    (_JP + "expected_salary_amount", "expected_salary_amount", "Availability · Expected salary"),
    (_JP + "expected_salary_unit", "expected_salary_unit", "Availability · Expected salary unit"),
    (_JP + "key_outcomes", "key_outcomes", "Key outcomes"),
    (_EE + "languages", "languages", "Languages"),
    (_EE + "certifications", "certifications", "Certifications"),
    (_JP + "open_to_work", "open_to_work", "Visibility · Open to work"),
    (_JP + "show_job_profile_on_public_profile", "show_job_profile_on_public_profile", "Visibility · Show job profile on my public profile"),
    (_JP + "let_signed_in_members_open_resume", "let_signed_in_members_open_resume", "Visibility · Let signed-in members open my resume"),
    (_JP + "share_resume_with_verified_businesses", "share_resume_with_verified_businesses", "Visibility · Share my resume with verified businesses"),
    # Not on the page (it shows them from Experience and Networking) but still returned.
    (_JP + "total_experience_years", "total_experience_years", "Total experience (years), from Experience"),
    (_JP + "current_company", "current_company", "Current company, from Experience"),
    (_JP + "current_designation", "current_designation", "Current designation, from Experience"),
    (_JP + "linkedin_url", "linkedin_url", "LinkedIn URL, from Networking"),
    ("career_preferences.mode", "mode", "I am"),
    ("career_preferences.job_category", "job_category", "Job Category"),
    ("career_preferences.employment_type", "employment_type", "Employment Type"),
    ("career_preferences.work_mode", "work_mode", "Work Mode"),
    ("career_preferences.preferred_country", "preferred_country", "Preferred Country"),
    ("career_preferences.preferred_state", "preferred_state", "Preferred State"),
    ("career_preferences.preferred_city", "preferred_city", "Preferred City"),
    ("career_preferences.experience_years_min", "experience_years_min", "Min Experience (years)"),
    ("career_preferences.experience_years_max", "experience_years_max", "Max Experience (years)"),
    ("career_preferences.salary_inr_per_year_min", "salary_inr_per_year_min", "Min Salary (INR / year)"),
    ("career_preferences.salary_inr_per_year_max", "salary_inr_per_year_max", "Max Salary (INR / year)"),
    ("career_preferences.target_roles", "target_roles", "Target Roles"),
    ("career_preferences.work_modes", "work_modes", "Work Modes"),
    ("career_preferences.preferred_locations", "preferred_locations", "Preferred Locations"),
    ("career_preferences.open_to_relocation", "open_to_relocation", "Open to Relocation"),
)
_WORDS = {"url": "URL", "inr": "INR", "linkedin": "LinkedIn", "id": "ID", "lpa": "LPA"}


class InvalidFieldConfigError(LegalBotError):
    code = "INVALID_FIELD_CONFIG"
    status_code = 422


class FieldConfigConflictError(LegalBotError):
    code = "FIELD_CONFIG_CONFLICT"
    status_code = 409


# --- Config models ----------------------------------------------------------------------------
class SubField(BaseModel):
    """One part of an entry in a group list (e.g. ``degree`` in an education entry)."""

    name: str
    type: FieldType
    options: list[str] = Field(default_factory=list)


class TabDef(BaseModel):
    id: str = Field(description="Stable tab ID; the result's top-level key.", examples=["basic_details"])
    label: str = Field(description="Tab name shown to users.", examples=["Basic Details"])


class FieldDef(BaseModel):
    id: str = Field(
        description="Stable field ID. Built-in: the canonical path (`basic_details.first_name`). "
        "Custom: `custom.<slug>`. Never changes.",
        examples=["basic_details.first_name"],
    )
    key: str = Field(description="Key in the result, inside its tab. Dots nest (`address.city`).", examples=["first_name"])
    label: str = Field(description="Label shown to users.", examples=["First name"])
    tab: str = Field(description="ID of the tab the field appears in.", examples=["basic_details"])
    enabled: bool = Field(default=True, description="Off = left out of the result and the form.")
    hint: str | None = Field(
        default=None,
        description="Extra instruction for the model about this field. Only for fields the model writes (`model_filled`).",
    )
    builtin: bool = Field(default=False, description="Read-only. Built-in fields can be turned off but not deleted.")
    type: FieldType = Field(default="text", description="Read-only for built-in fields.")
    options: list[str] = Field(default_factory=list, description="Allowed values for `select` / `multiselect`.")
    subfields: list[SubField] = Field(default_factory=list, description="Read-only. Parts of each entry of a `group_list`.")
    model_filled: bool = Field(
        default=True,
        description="Read-only. True when the model writes this field; false when code derives it from other fields.",
    )
    check_in_resume: bool = Field(
        default=True,
        description="Custom fields: keep a value only if it appears in the resume text (text, date, number, list).",
    )


class ProfileFieldConfig(BaseModel):
    version: int = Field(default=0, description="Increases with every save. Send it back with PUT.")
    updated_at: datetime | None = None
    updated_by: str | None = Field(default=None, description="Admin ID of the last change.")
    tabs: list[TabDef]
    fields: list[FieldDef] = Field(description="All fields, in display order.")


class ProfileFieldConfigUpdate(BaseModel):
    """Body of PUT: the whole layout. Read-only parts of built-in fields are ignored."""

    version: int = Field(description="The `version` you loaded; a newer saved version means someone else saved first (409).")
    tabs: list[TabDef]
    fields: list[FieldDef]


# --- Built-in fields, read from BONCProfileExtraction ----------------------------------------
def _unwrap(ann: Any) -> Any:
    origin = get_origin(ann)
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(ann) if a is not type(None)]
        if len(args) == 1:
            return _unwrap(args[0])
    return ann


def _is_model(ann: Any) -> bool:
    return inspect.isclass(ann) and issubclass(ann, BaseModel)


def _describe(ann: Any) -> tuple[str, list[str], list[SubField]]:
    ann = _unwrap(ann)
    origin = get_origin(ann)
    if origin is Literal:
        return "select", [str(a) for a in get_args(ann)], []
    if origin in (list, tuple, set):
        inner = _unwrap(get_args(ann)[0]) if get_args(ann) else str
        if get_origin(inner) is Literal:
            return "multiselect", [str(a) for a in get_args(inner)], []
        if _is_model(inner):
            subs = [
                SubField(name=n, type=t, options=o)
                for n, f in inner.model_fields.items()
                for t, o, _ in [_describe(f.annotation)]
            ]
            return "group_list", [], subs
        return "list", [], []
    if _is_model(ann):
        return "object", [], []
    if ann is bool:
        return "boolean", [], []
    if ann in (int, float):
        return "number", [], []
    return "text", [], []


def _humanize(name: str) -> str:
    text = " ".join(_WORDS.get(w, w) for w in name.split("_"))
    return text[:1].upper() + text[1:]


def _walk(model: type[BaseModel], prefix: str = "") -> Iterable[tuple[str, Any]]:
    for name, f in model.model_fields.items():
        ann = _unwrap(f.annotation)
        if _is_model(ann):
            yield from _walk(ann, f"{prefix}{name}.")
        else:
            yield f"{prefix}{name}", f.annotation


def _model_paths() -> set[str]:
    """Paths the model writes, from the JSON schema it is held to (objects are walked, lists are not)."""
    from app.services.profile_extractor import PROFILE_OUTPUT_SCHEMA

    out: set[str] = set()

    def walk(schema: dict[str, Any], prefix: str) -> None:
        for name, sub in schema.get("properties", {}).items():
            path = f"{prefix}{name}"
            out.add(path)
            if sub.get("type") == "object":
                walk(sub, path + ".")

    walk(PROFILE_OUTPUT_SCHEMA, "")
    return out


def model_path(field_id: str, paths: set[str] | None = None) -> str | None:
    """The key the model writes for a built-in field (``…skills.primary`` -> ``…skills``), or None."""
    paths = paths if paths is not None else _model_paths()
    parts = field_id.split(".")
    for n in range(len(parts), 1, -1):
        cand = ".".join(parts[:n])
        if cand in paths:
            return cand
    return None


def builtin_fields() -> list[FieldDef]:
    """Every built-in field with its default place: the tabs, keys, labels and order of the BONC
    profile page. Job Profile copies of Education & Experience lists (skills, tools, languages, …)
    are kept under ``job_profile.<key>`` and turned off, so each value appears once."""
    paths = _model_paths()
    found: dict[str, FieldDef] = {}
    for section, f in BONCProfileExtraction.model_fields.items():
        ann = _unwrap(f.annotation)
        if not _is_model(ann):
            continue  # profile_image is always returned at the top level
        for rel, field_ann in _walk(ann):
            ftype, options, subs = _describe(field_ann)
            fid = f"{section}.{rel}"
            found[fid] = FieldDef(
                id=fid, key=rel, label=" · ".join(_humanize(p) for p in rel.split(".")),
                tab=SECTION_TAB.get(section, section), builtin=True, type=ftype,
                options=options, subfields=subs, model_filled=model_path(fid, paths) is not None,
            )

    out: list[FieldDef] = []
    used: dict[str, set[str]] = {}
    for fid, key, label in _DEFAULT_FIELDS:
        if fid in found:
            field = found.pop(fid).model_copy(update={"key": key, "label": label})
            used.setdefault(field.tab, set()).add(key)
            out.append(field)
    for field in found.values():  # not placed above: a duplicate, or new in the schema
        section, rel = field.id.split(".", 1)
        if rel in used.setdefault(field.tab, set()):
            field = field.model_copy(update={
                "key": f"{section}.{rel}", "label": f"{_COPY_LABELS.get(rel, field.label)} ({SECTION_LABEL_COPY.get(section, section)} copy)",
                "enabled": False,
            })
        used[field.tab].add(field.key)
        out.append(field)
    return out


SECTION_LABEL_COPY = {"job_profile": "Job Profile", "education_and_experience": "Education & Experience"}
_COPY_LABELS = {
    "skills.primary": "Primary skills", "skills.secondary": "Secondary skills", "tools": "Tools & platforms",
    "sub_domains": "Sub-domains", "industry_clusters": "Industry clusters", "languages": "Languages",
    "certifications": "Certifications",
}


def default_tabs() -> list[TabDef]:
    return [TabDef(id=tab_id, label=label) for tab_id, label in DEFAULT_TABS]


def default_config() -> ProfileFieldConfig:
    return ProfileFieldConfig(tabs=default_tabs(), fields=builtin_fields())


# --- Validation / merge -----------------------------------------------------------------------
def custom_slug(field: FieldDef) -> str:
    return field.id[len(CUSTOM_PREFIX):]


def _clean_text(value: str | None, limit: int) -> str | None:
    text = re.sub(r"\s+", " ", value or "").strip()
    return text[:limit] if text else None


def normalise(tabs: list[TabDef], fields: list[FieldDef]) -> tuple[list[TabDef], list[FieldDef]]:
    """Check an admin's layout and fill in the read-only parts. Raises InvalidFieldConfigError
    listing every problem. Built-in fields missing from ``fields`` are added back with defaults."""
    problems: list[str] = []
    defaults = {f.id: f for f in builtin_fields()}

    tab_ids: list[str] = []
    clean_tabs: list[TabDef] = []
    for t in tabs:
        label = _clean_text(t.label, 60)
        if not _SLUG_RE.match(t.id or "") or t.id in _RESERVED_TAB_IDS:
            problems.append(f"Tab ID {t.id!r} must be lowercase letters, digits and _ (starting with a letter).")
        elif t.id in tab_ids:
            problems.append(f"Tab ID {t.id!r} is used twice.")
        if not label:
            problems.append(f"Tab {t.id!r} needs a name.")
        tab_ids.append(t.id)
        clean_tabs.append(TabDef(id=t.id, label=label or t.id))
    if not clean_tabs:
        problems.append("At least one tab is needed.")
    if len(clean_tabs) > MAX_TABS:
        problems.append(f"At most {MAX_TABS} tabs.")

    seen: set[str] = set()
    out: list[FieldDef] = []
    custom_count = 0
    for f in fields:
        if f.id in seen:
            problems.append(f"Field {f.id!r} appears twice.")
            continue
        seen.add(f.id)
        label = _clean_text(f.label, 100)
        hint = _clean_text(f.hint, MAX_HINT_CHARS)
        if f.id in defaults:
            base = defaults[f.id]
            field = base.model_copy(update={
                "key": f.key, "label": label or base.label, "tab": f.tab, "enabled": f.enabled,
                "hint": hint if base.model_filled else None,
            })
        elif f.id.startswith(CUSTOM_PREFIX):
            custom_count += 1
            slug = f.id[len(CUSTOM_PREFIX):]
            if not _SLUG_RE.match(slug):
                problems.append(f"Custom field ID {f.id!r}: after 'custom.' use lowercase letters, digits and _ (max 40).")
            if f.type not in CUSTOM_TYPES:
                problems.append(f"Custom field {f.id!r}: type must be one of {', '.join(CUSTOM_TYPES)}.")
            options: list[str] = []
            if f.type in ("select", "multiselect"):
                options = list(dict.fromkeys(o for o in (_clean_text(x, 100) for x in f.options) if o))
                if not options:
                    problems.append(f"Custom field {f.id!r}: a {f.type} needs at least one option.")
                if len(options) > MAX_OPTIONS:
                    problems.append(f"Custom field {f.id!r}: at most {MAX_OPTIONS} options.")
            if not label:
                problems.append(f"Custom field {f.id!r} needs a label.")
            field = FieldDef(
                id=f.id, key=f.key, label=label or slug, tab=f.tab, enabled=f.enabled, hint=hint,
                builtin=False, type=f.type, options=options, model_filled=True,
                check_in_resume=f.check_in_resume and f.type not in ("boolean", "select", "multiselect"),
            )
        else:
            problems.append(f"Unknown field {f.id!r}. New fields need an ID starting with 'custom.'.")
            continue
        if not _KEY_RE.match(field.key or ""):
            problems.append(f"Field {field.label!r}: key {field.key!r} must be lowercase letters, digits and _, "
                            "parts joined by dots (max 4 parts).")
        if field.tab not in tab_ids:
            problems.append(f"Field {field.label!r} is in tab {field.tab!r}, which does not exist.")
        out.append(field)

    if custom_count > MAX_CUSTOM_FIELDS:
        problems.append(f"At most {MAX_CUSTOM_FIELDS} custom fields (each one adds work for the model).")
    for fid, base in defaults.items():  # built-ins can be turned off, not deleted
        if fid not in seen:
            out.append(base.model_copy(update={"tab": base.tab if base.tab in tab_ids else (tab_ids[0] if tab_ids else base.tab)}))

    # Keys must not collide inside a tab: "salary" and "salary.min" can't both exist.
    by_tab: dict[str, list[FieldDef]] = {}
    for f in out:
        if f.enabled:
            by_tab.setdefault(f.tab, []).append(f)
    for tab, items in by_tab.items():
        keys = sorted({f.key for f in items})
        counts: dict[str, int] = {}
        for f in items:
            counts[f.key] = counts.get(f.key, 0) + 1
        problems += [f"Tab {tab!r}: key {k!r} is used by {n} fields." for k, n in counts.items() if n > 1]
        problems += [f"Tab {tab!r}: key {a!r} clashes with {b!r}." for a in keys for b in keys if b.startswith(a + ".")]

    if problems:
        raise InvalidFieldConfigError("The field layout has problems: " + " ".join(problems[:5]),
                                      details={"problems": problems})
    return clean_tabs, out


# --- Store ------------------------------------------------------------------------------------
class ProfileFieldStore:
    """Loads and saves the layout (one JSON file, written atomically)."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._cached: ProfileFieldConfig | None = None

    def get(self) -> ProfileFieldConfig:
        with self._lock:
            if self._cached is None:
                self._cached = self._load()
            return self._cached.model_copy(deep=True)

    def _load(self) -> ProfileFieldConfig:
        if not self._path or not self._path.exists():
            return default_config()
        try:
            saved = ProfileFieldConfig.model_validate_json(self._path.read_text(encoding="utf-8"))
            tabs, fields = normalise(saved.tabs, saved.fields)
            return saved.model_copy(update={"tabs": tabs, "fields": fields})
        except (ValidationError, InvalidFieldConfigError, OSError, ValueError) as exc:
            # A field removed from or renamed in code can make an old file invalid: use the
            # defaults rather than fail every resume, and keep the file for the admin to fix.
            logger.warning("Ignoring saved profile field layout %s: %s", self._path, exc)
            return default_config()

    def _write(self, config: ProfileFieldConfig) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(config.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def save(self, update: ProfileFieldConfigUpdate, actor: str | None = None) -> ProfileFieldConfig:
        tabs, fields = normalise(update.tabs, update.fields)
        with self._lock:
            current = self._cached if self._cached is not None else self._load()
            if update.version != current.version:
                raise FieldConfigConflictError(
                    f"The layout was changed by someone else (version {current.version}, you sent {update.version}). "
                    "Reload it and apply your changes again.",
                    details={"current_version": current.version},
                )
            saved = ProfileFieldConfig(
                version=current.version + 1, updated_at=datetime.now(timezone.utc), updated_by=actor,
                tabs=tabs, fields=fields,
            )
            self._write(saved)
            self._cached = saved
            return saved.model_copy(deep=True)

    def reset(self, actor: str | None = None) -> ProfileFieldConfig:
        with self._lock:
            current = self._cached if self._cached is not None else self._load()
            base = default_config()
            saved = base.model_copy(update={
                "version": current.version + 1, "updated_at": datetime.now(timezone.utc), "updated_by": actor,
            })
            self._write(saved)
            self._cached = saved
            return saved.model_copy(deep=True)


# --- Result layout ----------------------------------------------------------------------------
def _get(data: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)
    return data


def _set(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        nxt = data.get(part)
        if not isinstance(nxt, dict):
            nxt = data[part] = {}
        data = nxt
    data[parts[-1]] = value


def empty_value(field: FieldDef) -> Any:
    return [] if field.type in ("list", "multiselect", "group_list") else None


def apply_layout(canonical: dict[str, Any], custom: dict[str, Any], config: ProfileFieldConfig) -> dict[str, Any]:
    """Re-shape a canonical profile (``BONCProfileExtraction.model_dump()``) into the admin's tabs
    and keys. Turned-off fields and empty tabs are left out; ``profile_image`` stays top-level."""
    out: dict[str, Any] = {}
    for tab in config.tabs:
        fields = [f for f in config.fields if f.enabled and f.tab == tab.id]
        if not fields:
            continue
        section: dict[str, Any] = {}
        for f in fields:
            value = _get(canonical, f.id) if f.builtin else custom.get(custom_slug(f), empty_value(f))
            _set(section, f.key, copy.deepcopy(value))
        out[tab.id] = section
    if "profile_image" in canonical:
        out["profile_image"] = canonical["profile_image"]
    return out


def form_layout(config: ProfileFieldConfig) -> dict[str, Any]:
    """What a frontend needs to draw the autofill form: enabled fields per tab, in order."""
    return {
        "version": config.version,
        "tabs": [
            {
                "id": tab.id,
                "label": tab.label,
                "fields": [
                    f.model_dump(include={"id", "key", "label", "type", "options", "subfields", "builtin"})
                    for f in config.fields if f.enabled and f.tab == tab.id
                ],
            }
            for tab in config.tabs
            if any(f.enabled and f.tab == tab.id for f in config.fields)
        ],
    }


# --- Model prompt and output for custom fields ------------------------------------------------
def active_custom_fields(config: ProfileFieldConfig | None) -> list[FieldDef]:
    return [f for f in (config.fields if config else []) if not f.builtin and f.enabled]


_TYPE_RULES = {
    "text": "short text copied from the resume, or null",
    "date": "the date as written in the resume, or null",
    "number": "a number only (no units or words), or null",
    "boolean": "true only if the resume clearly says so, false if it clearly says not, otherwise null",
    "list": "a list of short items copied from the resume, or []",
}


def prompt_additions(config: ProfileFieldConfig | None) -> tuple[str | None, list[str], list[str]]:
    """(JSON block for the custom fields or None, extra field-note lines, extra allowed-value lines)."""
    if config is None:
        return None, [], []
    paths = _model_paths()
    notes: list[str] = []
    for f in config.fields:
        if f.builtin and f.enabled and f.hint and f.model_filled and (mp := model_path(f.id, paths)):
            notes.append(f"- {mp}: {f.hint}")
    custom = active_custom_fields(config)
    enums: list[str] = []
    block = None
    if custom:
        rows = [f'    "{custom_slug(f)}": {"[]" if f.type in ("list", "multiselect") else "null"}' for f in custom]
        block = f'  "{PROMPT_CUSTOM_KEY}": {{\n' + ",\n".join(rows) + "\n  }"
        for f in custom:
            path = f"{PROMPT_CUSTOM_KEY}.{custom_slug(f)}"
            if f.type == "select":
                rule = "one of the allowed values below, or null"
                enums.append(f"- {path}: {', '.join(f.options)}")
            elif f.type == "multiselect":
                rule = "any of the allowed values below, or []"
                enums.append(f"- {path}: {', '.join(f.options)}")
            else:
                rule = _TYPE_RULES[f.type]
            notes.append(f"- {path} ({f.label}): {f.hint + ' ' if f.hint else ''}Write {rule}.")
    return block, notes, enums


def custom_output_schema(config: ProfileFieldConfig | None) -> dict[str, Any] | None:
    custom = active_custom_fields(config)
    if not custom:
        return None
    nullable = {
        "text": {"type": ["string", "null"]}, "date": {"type": ["string", "null"]},
        "select": {"type": ["string", "null"]}, "number": {"type": ["number", "string", "null"]},
        "boolean": {"type": ["boolean", "null"]},
    }
    props = {
        custom_slug(f): ({"type": "array", "items": {"type": "string"}, "maxItems": 20}
                         if f.type in ("list", "multiselect") else nullable[f.type])
        for f in custom
    }
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


# --- Cleaning the model's custom values -------------------------------------------------------
def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _as_text(value: Any, limit: int = 500) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if not text or text.lower() in {"null", "none", "n/a", "na", "-"}:
        return None
    return text[:limit]


def clean_custom_values(raw: Any, config: ProfileFieldConfig | None, resume_text: str) -> dict[str, Any]:
    """Type-check the model's custom values and, where asked, keep only values found in the resume."""
    raw = raw if isinstance(raw, dict) else {}
    squashed = _norm(resume_text or "")

    def found(text: str) -> bool:
        """Exact (ignoring case, spaces and punctuation), or most words of a long value."""
        if not resume_text:
            return True
        key = _norm(text)
        if len(key) < 3 or key in squashed:
            return True
        words = [w for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= 4]
        return len(words) >= 3 and sum(w in squashed for w in words) * 3 >= len(words) * 2

    out: dict[str, Any] = {}
    for f in active_custom_fields(config):
        value = raw.get(custom_slug(f))
        result: Any = empty_value(f)
        if f.type in ("text", "date"):
            text = _as_text(value)
            result = text if text and (not f.check_in_resume or found(text)) else None
        elif f.type == "number":
            text = _as_text(value, 50)
            m = re.search(r"-?\d[\d,]*(?:\.\d+)?", text or "")
            if m:
                num = float(m.group().replace(",", ""))
                digits = m.group().replace(",", "").split(".")[0].lstrip("-")
                if not f.check_in_resume or not resume_text or digits in re.sub(r"[^0-9]", "", resume_text):
                    result = int(num) if num.is_integer() else num
        elif f.type == "boolean":
            if isinstance(value, bool):
                result = value
            elif (text := (_as_text(value) or "").lower()) in {"true", "yes"}:
                result = True
            elif text in {"false", "no"}:
                result = False
        elif f.type == "select":
            text = _as_text(value)
            result = next((o for o in f.options if text and _norm(o) == _norm(text)), None)
        elif f.type in ("list", "multiselect"):
            items = value if isinstance(value, list) else ([value] if value else [])
            picked: list[str] = []
            for item in items:
                text = _as_text(item, 200)
                if not text:
                    continue
                if f.type == "multiselect":
                    text = next((o for o in f.options if _norm(o) == _norm(text)), None)
                elif f.check_in_resume and not found(text):
                    text = None
                if text and text not in picked:
                    picked.append(text)
            result = picked[:20]
        out[custom_slug(f)] = result
    return out


def config_summary(config: ProfileFieldConfig) -> str:
    """Short text for logs."""
    off = sum(1 for f in config.fields if not f.enabled)
    custom = len([f for f in config.fields if not f.builtin])
    hints = sum(1 for f in config.fields if f.hint)
    return json.dumps({"version": config.version, "off": off, "custom": custom, "hints": hints})


# --- Response models for the form layout ----------------------------------------------------
class FormField(BaseModel):
    id: str
    key: str
    label: str
    type: FieldType
    options: list[str] = Field(default_factory=list)
    subfields: list[SubField] = Field(default_factory=list)
    builtin: bool


class FormTab(BaseModel):
    id: str
    label: str
    fields: list[FormField]


class FormLayout(BaseModel):
    version: int = Field(description="Layout version; changes whenever an admin saves.")
    tabs: list[FormTab] = Field(description="Tabs in order, each with its enabled fields in order. Empty tabs are left out.")


class PromptPreview(BaseModel):
    system: str = Field(description="The model's system prompt (fixed).")
    user: str = Field(description="The user prompt with the admin's hints and custom fields; the resume text goes at the end.")
    output_schema: dict[str, Any] = Field(description="JSON schema the model's reply is held to.")
