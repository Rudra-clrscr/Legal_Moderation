"""Admin-controlled layout of the resume autofill fields (app/services/profile_fields.py):
rename, move, turn off, model hints, custom fields, and the API around them."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes import _field_store
from app.main import create_app
from app.profile_schemas import BONCProfileExtraction
from app.services.profile_extractor import PROFILE_OUTPUT_SCHEMA, build_profile_prompt, profile_output_schema
from app.services.profile_fields import (
    FieldConfigConflictError,
    FieldDef,
    InvalidFieldConfigError,
    ProfileFieldConfigUpdate,
    ProfileFieldStore,
    apply_layout,
    builtin_fields,
    clean_custom_values,
    default_config,
    form_layout,
    normalise,
)
from tests.conftest import StubLLM, make_text_pdf
from tests.test_profile_extraction import RESUME_PAGES, SAMPLE_LLM_JSON, build_test_container

FIXTURES = Path(__file__).parent / "fixtures"


def update_from(config, **changes) -> ProfileFieldConfigUpdate:
    body = config.model_dump()
    body.update(changes)
    return ProfileFieldConfigUpdate.model_validate(body)


def edit(config, field_id, **changes):
    for f in config.fields:
        if f.id == field_id:
            for k, v in changes.items():
                setattr(f, k, v)
            return config
    raise KeyError(field_id)


def sample_profile() -> dict:
    return BONCProfileExtraction.model_validate(SAMPLE_LLM_JSON).model_dump(mode="json")


# --- Defaults -----------------------------------------------------------------------------------
def test_default_layout_follows_the_profile_page():
    canonical = sample_profile()
    cfg = default_config()
    assert [(t.id, t.label) for t in cfg.tabs] == [
        ("basic_details", "Basic Details"), ("networking", "Networking"),
        ("work_details", "Work & Details"), ("career_preferences", "Career Preferences"),
    ]
    normalise(cfg.tabs, cfg.fields)  # valid as it is: no key clashes
    out = apply_layout(canonical, {}, cfg)
    assert list(out) == ["basic_details", "networking", "work_details", "career_preferences", "profile_image"]
    assert out["basic_details"] == canonical["basic_details"]
    assert out["networking"] == canonical["networking"]
    assert out["career_preferences"] == canonical["career_preferences"]
    work = out["work_details"]
    ee, jp = canonical["education_and_experience"], canonical["job_profile"]
    assert list(work)[:5] == ["resume_file_name", "experience", "education", "skills", "target_roles"]
    assert work["experience"] == ee["experience"] and work["skills"] == ee["skills"]
    assert work["notice_period_value"] == jp["notice_period_value"] and work["key_outcomes"] == jp["key_outcomes"]
    assert "job_profile" not in work  # the Job Profile copies of the lists are off


def test_every_builtin_field_has_a_place():
    """A field added to the schema must get a place in the default layout (or be a turned-off copy)."""
    from app.services.profile_fields import _DEFAULT_FIELDS

    placed = {fid for fid, _, _ in _DEFAULT_FIELDS}
    ids = {f.id for f in builtin_fields()}
    assert placed <= ids, placed - ids  # no stale IDs
    assert {f.id for f in builtin_fields() if f.id not in placed and f.enabled} == set()


def test_default_prompt_and_schema_are_unchanged():
    """The tuned prompt must stay byte-identical while no admin hint or custom field exists."""
    snapshot = (FIXTURES / "profile_prompt_default.txt").read_text(encoding="utf-8")
    assert build_profile_prompt("RESUME TEXT HERE") == snapshot
    assert build_profile_prompt("RESUME TEXT HERE", default_config()) == snapshot
    schema = json.dumps(profile_output_schema(default_config()), indent=1, sort_keys=True)
    assert schema == (FIXTURES / "profile_schema_default.json").read_text(encoding="utf-8")
    assert profile_output_schema(default_config()) is PROFILE_OUTPUT_SCHEMA


def test_builtin_fields_come_from_the_schema():
    fields = {f.id: f for f in builtin_fields()}
    assert fields["basic_details.first_name"].type == "text" and fields["basic_details.first_name"].model_filled
    assert fields["basic_details.gender"].options == ["Male", "Female", "Other"]
    assert fields["basic_details.primary_address.city"].key == "primary_address.city"
    edu = fields["education_and_experience.education"]
    assert edu.type == "group_list" and "degree" in [s.name for s in edu.subfields]
    assert fields["career_preferences.work_modes"].type == "multiselect"
    # Job Profile is derived by code from other fields, so a model hint would do nothing.
    assert not fields["job_profile.current_company"].model_filled
    assert fields["education_and_experience.skills.primary"].model_filled  # the model writes "skills"
    assert "profile_image" not in fields


# --- Rename, move, turn off ---------------------------------------------------------------------
def test_rename_move_and_turn_off(tmp_path):
    store = ProfileFieldStore(tmp_path / "fields.json")
    cfg = store.get()
    cfg.tabs.append(type(cfg.tabs[0])(id="contact", label="Contact"))
    edit(cfg, "basic_details.first_name", key="given_name", label="Given name")
    edit(cfg, "basic_details.alternate_phone_number", tab="contact", key="phone.alternate")
    edit(cfg, "basic_details.gender", enabled=False)
    saved = store.save(update_from(cfg), actor="admin-1")
    assert saved.version == 1 and saved.updated_by == "admin-1"

    out = apply_layout(sample_profile(), {}, saved)
    assert out["basic_details"]["given_name"] == "Aarav"
    assert "first_name" not in out["basic_details"] and "gender" not in out["basic_details"]
    assert out["contact"] == {"phone": {"alternate": sample_profile()["basic_details"]["alternate_phone_number"]}}

    layout = form_layout(saved)
    basic = next(t for t in layout["tabs"] if t["id"] == "basic_details")
    assert [f["label"] for f in basic["fields"]][0] == "Given name"
    assert all(f["key"] != "gender" for f in basic["fields"])

    # Saved to disk: a fresh store (e.g. after a restart) reads the same layout.
    again = ProfileFieldStore(tmp_path / "fields.json").get()
    assert again.version == 1 and again.model_dump() == saved.model_dump()


def test_empty_tab_is_left_out_and_order_follows_the_list(tmp_path):
    store = ProfileFieldStore(None)
    cfg = store.get()
    for f in cfg.fields:
        if f.tab == "career_preferences":
            f.enabled = False
    cfg.fields.reverse()
    saved = store.save(update_from(cfg))
    out = apply_layout(sample_profile(), {}, saved)
    assert "career_preferences" not in out
    assert list(out["basic_details"])[0] == list(reversed(list(sample_profile()["basic_details"])))[0]


def test_builtin_fields_cannot_be_deleted_and_read_only_parts_are_kept():
    store = ProfileFieldStore(None)
    cfg = store.get()
    cfg.fields = [f for f in cfg.fields if f.id != "networking.about"]
    edit(cfg, "basic_details.gender", type="text", options=["X"], hint="never guess")
    edit(cfg, "job_profile.current_company", hint="pick the latest employer")
    saved = store.save(update_from(cfg))
    by_id = {f.id: f for f in saved.fields}
    assert "networking.about" in by_id  # added back
    assert by_id["basic_details.gender"].type == "select" and by_id["basic_details.gender"].options == ["Male", "Female", "Other"]
    assert by_id["basic_details.gender"].hint is None  # the model no longer writes gender, so no hint
    assert by_id["job_profile.current_company"].hint is None  # derived field: the model never sees it


# --- Validation, conflicts, reset ---------------------------------------------------------------
@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: edit(c, "basic_details.first_name", key="First Name"), "key 'First Name'"),
        (lambda c: edit(c, "basic_details.first_name", key="last_name"), "is used by 2 fields"),
        (lambda c: edit(c, "basic_details.first_name", key="primary_address"), "clashes with"),
        (lambda c: edit(c, "basic_details.first_name", tab="nowhere"), "does not exist"),
        (lambda c: c.fields.append(FieldDef(id="extra", key="extra", label="Extra", tab="basic_details")), "Unknown field"),
        (lambda c: c.fields.append(FieldDef(id="custom.level", key="level", label="Level", tab="basic_details", type="select")),
         "needs at least one option"),
        (lambda c: c.fields.append(FieldDef(id="custom.x", key="x", label="X", tab="basic_details", type="group_list")),
         "type must be one of"),
        (lambda c: c.tabs.append(type(c.tabs[0])(id="basic_details", label="Again")), "used twice"),
    ],
)
def test_invalid_layouts_are_refused_with_every_problem(change, message):
    store = ProfileFieldStore(None)
    cfg = store.get()
    change(cfg)
    with pytest.raises(InvalidFieldConfigError) as exc:
        store.save(update_from(cfg))
    assert any(message in p for p in exc.value.details["problems"]), exc.value.details
    assert store.get().version == 0  # nothing saved


def test_stale_version_conflicts_and_reset(tmp_path):
    store = ProfileFieldStore(tmp_path / "f.json")
    first = store.get()
    store.save(update_from(edit(store.get(), "basic_details.first_name", label="Name")))
    with pytest.raises(FieldConfigConflictError):
        store.save(update_from(first))  # still version 0
    reset = store.reset(actor="admin-2")
    assert reset.version == 2 and reset.updated_by == "admin-2"
    assert {f.id: f.label for f in reset.fields}["basic_details.first_name"] == "First Name"


def test_broken_saved_file_falls_back_to_defaults(tmp_path):
    path = tmp_path / "f.json"
    path.write_text('{"tabs": [], "fields": "nope"}', encoding="utf-8")
    assert ProfileFieldStore(path).get().model_dump() == default_config().model_dump()


# --- Hints and custom fields reach the model ------------------------------------------------------
def with_custom_fields():
    store = ProfileFieldStore(None)
    cfg = store.get()
    edit(cfg, "education_and_experience.skills.primary", hint="Prefer technical skills over soft skills.")
    cfg.fields += [
        FieldDef(id="custom.notice_period", key="notice_period", label="Notice period", tab="work_details",
                 type="text", hint="As stated, e.g. '30 days'."),
        FieldDef(id="custom.years_experience", key="years", label="Years of experience", tab="work_details", type="number"),
        FieldDef(id="custom.willing_to_travel", key="travel", label="Willing to travel", tab="career_preferences", type="boolean"),
        FieldDef(id="custom.seniority", key="seniority", label="Seniority", tab="work_details", type="select",
                 options=["Junior", "Mid", "Senior"]),
        FieldDef(id="custom.cities", key="cities", label="Cities worked in", tab="networking", type="list"),
    ]
    return store.save(update_from(cfg))


def test_hints_and_custom_fields_are_added_to_the_prompt_and_schema():
    cfg = with_custom_fields()
    prompt = build_profile_prompt("RESUME", cfg)
    assert ',"custom_fields":{"notice_period":null,' in prompt  # the shape is shown on one line
    assert '"cities":[]}}\n\nWrite the JSON on one line' in prompt
    assert "- education_and_experience.skills: Prefer technical skills over soft skills." in prompt
    assert "- custom_fields.notice_period (Notice period): As stated, e.g. '30 days'. Write short text" in prompt
    assert "- custom_fields.seniority: Junior, Mid, Senior\n\n<resume_text>" in prompt
    # The rest of the tuned prompt is untouched.
    default = (FIXTURES / "profile_prompt_default.txt").read_text(encoding="utf-8").replace("RESUME TEXT HERE", "RESUME")
    assert prompt.startswith(default.split("]}}\n\nWrite the JSON")[0] + "]}")
    schema = profile_output_schema(cfg)
    assert "custom_fields" in schema["required"]
    assert schema["properties"]["custom_fields"]["properties"]["years_experience"]["type"] == ["number", "string", "null"]
    assert "custom_fields" not in PROFILE_OUTPUT_SCHEMA["properties"]  # the shared default is never modified


def test_custom_values_are_typed_and_checked_against_the_resume():
    cfg = with_custom_fields()
    resume = "Notice period: 30 days. 7 years in Gurgaon and Pune. Senior engineer."
    raw = {
        "notice_period": "30 days", "years_experience": "7 years", "willing_to_travel": "yes",
        "seniority": "senior", "cities": ["Gurgaon", "Pune", "Mumbai", "Gurgaon"],
    }
    assert clean_custom_values(raw, cfg, resume) == {
        "notice_period": "30 days", "years_experience": 7, "willing_to_travel": True,
        "seniority": "Senior", "cities": ["Gurgaon", "Pune"],  # Mumbai is not in the resume
    }
    invented = {"notice_period": "90 days", "years_experience": 12, "seniority": "Principal", "cities": "Delhi"}
    assert clean_custom_values(invented, cfg, resume) == {
        "notice_period": None, "years_experience": None, "willing_to_travel": None, "seniority": None, "cities": [],
    }


# --- API -----------------------------------------------------------------------------------------
@pytest.fixture
def api(tmp_path):
    reply = dict(SAMPLE_LLM_JSON)
    reply["custom_fields"] = {"notice_period": "Immediate", "seniority": "Senior"}
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(reply)))
    with TestClient(create_app(container=container)) as client:
        yield client, container


def test_admin_api_round_trip(api):
    client, container = api
    cfg = client.get("/api/admin/profile-fields").json()
    assert cfg["version"] == 0 and len(cfg["tabs"]) == 4

    for f in cfg["fields"]:
        if f["id"] == "basic_details.first_name":
            f["key"], f["label"] = "given_name", "Given name"
    cfg["fields"].append({"id": "custom.notice_period", "key": "notice_period", "label": "Notice period",
                          "tab": "work_details", "type": "text", "hint": "As stated in the resume."})
    saved = client.put("/api/admin/profile-fields", json=cfg)
    assert saved.status_code == 200, saved.text
    assert saved.json()["version"] == 1
    assert (container.settings.data_dir / "profile_fields.json").exists()

    stale = client.put("/api/admin/profile-fields", json=cfg)  # still version 0
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "FIELD_CONFIG_CONFLICT"

    bad = dict(cfg, version=1, fields=cfg["fields"] + [{"id": "oops", "key": "k", "label": "L", "tab": "basic_details"}])
    res = client.put("/api/admin/profile-fields", json=bad)
    assert res.status_code == 422 and res.json()["error"]["code"] == "INVALID_FIELD_CONFIG"
    assert res.json()["error"]["details"]["problems"]

    form = client.get("/api/profile/fields").json()
    job = next(t for t in form["tabs"] if t["id"] == "work_details")
    assert job["fields"][-1] == {"id": "custom.notice_period", "key": "notice_period", "label": "Notice period",
                                 "type": "text", "options": [], "subfields": [], "builtin": False}

    preview = client.post("/api/admin/profile-fields/prompt-preview", json=saved.json()).json()
    assert "custom_fields.notice_period (Notice period): As stated in the resume." in preview["user"]
    assert "custom_fields" in preview["output_schema"]["properties"]

    reset = client.post("/api/admin/profile-fields/reset").json()
    assert reset["version"] == 2 and not any(f["id"].startswith("custom.") for f in reset["fields"])


def test_extraction_follows_the_layout(api, tmp_path):
    client, container = api
    store = _field_store(container)  # the store the routes use
    cfg = store.get()
    edit(cfg, "basic_details.first_name", key="given_name")
    cfg.fields.append(FieldDef(id="custom.notice_period", key="notice", label="Notice period", tab="work_details", type="text",
                               check_in_resume=False))
    store.save(update_from(cfg))
    pdf = make_text_pdf(RESUME_PAGES)

    res = client.post("/api/profile/extract-resume", files={"file": ("cv.pdf", pdf, "application/pdf")})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["basic_details"]["given_name"] == "Aarav" and "first_name" not in body["basic_details"]
    assert body["work_details"]["notice"] == "Immediate"
    assert "custom_fields" in container.llm.calls[-1][1].content  # the model was asked for it

    canonical = client.post("/api/profile/extract-resume?layout=canonical",
                            files={"file": ("cv.pdf", pdf, "application/pdf")}).json()
    assert canonical["basic_details"]["first_name"] == "Aarav"
    assert "notice" not in canonical["job_profile"] and "Immediate" not in json.dumps(canonical)

    with client.stream("POST", "/api/profile/extract-resume?stream=true",
                       files={"file": ("cv.pdf", pdf, "application/pdf")}) as stream:
        text = "".join(stream.iter_text())
    result = json.loads(text.split("event: result\ndata: ")[1].split("\n")[0])
    assert result["basic_details"]["given_name"] == "Aarav" and result["work_details"]["notice"] == "Immediate"
