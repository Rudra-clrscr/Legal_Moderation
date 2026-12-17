"""Field memory: the known skills, tools and industries autofill uses before and after the model."""

from __future__ import annotations

import copy
import json
import sqlite3

from fastapi.testclient import TestClient

from app.main import create_app
from app.profile_schemas import BONCProfileExtraction
from app.services.field_memory import FieldMemory, MemoryTermInput, MemoryTermUpdate, term_key
from app.services.profile_extractor import build_profile_prompt
from app.services.profile_grounding import ground_profile
from tests.conftest import StubLLM
from tests.test_profile_extraction import SAMPLE_LLM_JSON, build_test_container
from tests.test_resume_jobs import UID, _resume, _wait_finished

RESUME = """PRIYA DAS
SKILLS
B2B Sales Management, Cold calling, Lead generation, Team Handling
Tools: Microsoft Excel, Salesforce, Tally Prime
EXPERIENCE
Northwind Banking Corporation
Business Analyst | Apr 2024 - Present
Handled the sales of corporate cards and worked on reactjs dashboards.
Eastern Petroleum Corporation Ltd.
Sales Assistant | Nov 2020 - Mar 2024
LEADERSHIP
Led a team of five.
"""


def _profile(**sections) -> BONCProfileExtraction:
    return BONCProfileExtraction.model_validate(sections)


def test_names_are_compared_without_case_spaces_or_dots_but_keep_plus_and_hash():
    assert term_key("Node.js") == term_key("NodeJS") == term_key("node js")
    assert term_key("C#") != term_key("C++") != term_key("C")


def test_the_prompt_lists_the_known_names_this_resume_contains():
    memory = FieldMemory(None, prompt_hint=True)
    assert FieldMemory(None).prompt_hint(RESUME) is None  # off by default (it made the 2B model worse)
    hint = memory.prompt_hint(RESUME)
    assert hint is not None and "List one only where the resume shows it" in hint
    skills = hint.split("- skills: ")[1].split("\n")[0].split(", ")
    tools = hint.split("- tools: ")[1].split(", ")
    # as the resume spells them, in its order; a spelling of a known name counts ("reactjs")
    assert skills[:4] == ["B2B Sales Management", "Cold calling", "Lead generation", "Team Handling"]
    assert tools == ["Microsoft Excel", "Salesforce", "Tally Prime", "reactjs"]
    # an everyday word counts only written as a skill name: not "sales of" in a sentence, not the
    # heading "LEADERSHIP"; and "Sales" adds nothing next to "B2B Sales Management"
    assert "Sales" not in skills and "Leadership" not in skills
    assert memory.prompt_hint("Nothing known here at all.") is None
    # it goes just before the resume, after the fixed instructions (which stay in the prompt cache)
    prompt = build_profile_prompt("RESUME TEXT", None, hint)
    assert prompt.index("Allowed enum values") < prompt.index(hint) < prompt.index("<resume_text>")
    assert build_profile_prompt("RESUME TEXT") == build_profile_prompt("RESUME TEXT", None, None)


def test_after_the_model_names_are_sorted_and_the_industry_comes_from_the_employers():
    memory = FieldMemory(None)
    model = {"education_and_experience": {
        "experience": [
            {"company_name": "Northwind Banking Corporation", "designation": "Business Analyst", "from_date": "Apr 2024", "to_date": "Present"},
            {"company_name": "Eastern Petroleum Corporation Ltd.", "designation": "Sales Assistant", "from_date": "Nov 2020", "to_date": "Mar 2024"},
        ],
        "skills": ["B2B Sales Management", "cold calling", "Lead generation", "Team Handling", "Salesforce", "Microsoft Excel"],
        "tools": ["Tally Prime", "Lead generation"],
        "industry_clusters": ["Technology & Software"],
    }}
    p = ground_profile(_profile(**model), RESUME, None, None, memory)
    ee = p.education_and_experience
    names = [s.name for s in [*ee.skills.primary, *ee.skills.secondary]]
    # the memory's capitals for the same name; a skill written as a tool goes back to skills, and
    # tools leave skills, lowest-ranked first, only while 5 skills stay
    assert names == ["B2B Sales Management", "Cold Calling", "Team Handling", "Salesforce", "Lead Generation"]
    assert ee.tools == ["Tally Prime", "Microsoft Excel"]
    # every employer's name says its industry: the model's guess goes
    assert ee.industry_clusters == ["Banking, Financial Services & Insurance", "Energy & Utilities"]
    assert p.job_profile.industry_clusters == ee.industry_clusters


def test_an_employer_whose_name_says_nothing_keeps_the_model_industry():
    memory = FieldMemory(None)
    model = {"education_and_experience": {
        "experience": [{"company_name": "Kestrel Labs"}, {"company_name": "Harbourline Pharma"}],
        "industry_clusters": ["Technology & Software"],
    }}
    ee = ground_profile(_profile(**model), "Kestrel Labs\nHarbourline Pharma\n", None, None, memory).education_and_experience
    assert ee.industry_clusters == ["Healthcare & Pharma", "Technology & Software"]


def test_an_admin_can_add_rename_and_block_names(tmp_path):
    memory = FieldMemory(tmp_path / "memory.db", prompt_hint=True)
    term = memory.add_term(MemoryTermInput(name="Forecourt Operations", kind="skill", aliases=["Forecourt Ops"]))
    assert term.source == "admin" and term.locked and term.aliases == ["Forecourt Ops"]
    assert "Forecourt Ops" in (memory.prompt_hint("SKILLS\nForecourt Ops, Cash handling") or "")
    blocked = memory.list_terms(query="Business Analyst").items
    assert not blocked  # not known yet
    analyst = memory.add_term(MemoryTermInput(name="Business Analyst", kind="skill", status="blocked"))
    model = {"education_and_experience": {"skills": ["Business Analyst", "Cold calling"]}}
    ee = ground_profile(_profile(**model), "Business Analyst\nCold calling", None, None, memory).education_and_experience
    assert [s.name for s in ee.skills.primary] == ["Cold Calling"]  # blocked: a job title, not a skill
    memory.update_term(analyst.id, MemoryTermUpdate(status="active"))
    assert memory.get_term(analyst.id).status == "active"
    # kept across restarts
    again = FieldMemory(tmp_path / "memory.db")
    assert again.get_term(term.id).name == "Forecourt Operations"


def test_it_learns_from_bonc_lists_and_from_what_users_change_after_autofill(tmp_path):
    db_file = tmp_path / "bonc_staging.db"
    reply = copy.deepcopy(SAMPLE_LLM_JSON)
    reply["education_and_experience"]["skills"] = ["Python APIs", "Payment Systems", "Invoicing", "Microservices"]
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(reply)))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"
    container.field_memory = FieldMemory(tmp_path / "memory.db")
    container.profile_extractor.memory = container.field_memory
    with TestClient(create_app(container=container)) as client:
        job = client.post("/api/profile/resume-jobs", files=_resume(), data={"user_id": UID}).json()
        assert _wait_finished(client, job["job_id"])["sql"]["saved"] is True
        assert client.get("/api/admin/field-memory").json()["users_tracked"] == 1

        # BONC's own list, and the user's edits on the profile page after autofill
        conn = sqlite3.connect(db_file)
        conn.execute("CREATE TABLE CandidateTaxonomy (Id INTEGER, Type TEXT, Name TEXT, IsActive INTEGER)")
        conn.executemany("INSERT INTO CandidateTaxonomy VALUES (?,?,?,1)", [(1, "Skill", "Forecourt Operations"), (2, "Tool", "Petrol Pump POS")])
        saved = [r[0] for r in conn.execute("SELECT Name FROM CandidateSkills WHERE UserId = ?", (UID,))]
        assert saved
        conn.execute("DELETE FROM CandidateSkills WHERE UserId = ? AND Name = ?", (UID, saved[0]))
        conn.execute("INSERT INTO CandidateSkills (Id, UserId, Kind, Name, Proficiency, SortOrder) VALUES ('x', ?, 'Primary', 'Fleet Card Sales', 7, 0)", (UID,))
        conn.commit()
        conn.close()

        reports = client.post("/api/admin/field-memory/sync").json()
        assert [r["target"] for r in reports] == ["staging"]  # no production database configured
        report = reports[0]
        assert report["error"] is None and report["taxonomy_added"] == 2
        assert report["users_checked"] == 1 and report["users_changed"] == 1
        assert report["names_added"] == 1 and report["names_removed"] == 1

        pending = client.get("/api/admin/field-memory/terms", params={"status": "pending"}).json()["items"]
        assert [(t["name"], t["source"], t["users_added"]) for t in pending] == [("Fleet Card Sales", "user_edit", 1)]
        assert client.get("/api/admin/field-memory/terms", params={"query": "Petrol Pump POS"}).json()["items"][0]["kind"] == "tool"
        # a pending name is not used until a second user adds it, or an admin approves it
        preview = client.post("/api/admin/field-memory/preview", json={"resume_text": "Fleet Card Sales, Forecourt Operations"}).json()
        assert [f["name"] for f in preview["found"]] == ["Sales", "Forecourt Operations"]  # not "Fleet Card Sales" yet
        approved = client.patch(f"/api/admin/field-memory/terms/{pending[0]['id']}", json={"status": "active"}).json()
        assert approved["status"] == "active" and approved["locked"] is True
        preview = client.post("/api/admin/field-memory/preview", json={"resume_text": "Fleet Card Sales, Forecourt Operations"}).json()
        assert [f["name"] for f in preview["found"]] == ["Fleet Card Sales", "Forecourt Operations"]

        # learned once: the same edits are not counted again
        again = client.post("/api/admin/field-memory/sync").json()[0]
        assert again["users_changed"] == 0 and again["names_added"] == 0

        # errors say what is wrong
        bad = client.post("/api/admin/field-memory/industry-terms", json={"industry": "Petrol", "term": "IOCL"})
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "UNKNOWN_INDUSTRY"
        dup = client.post("/api/admin/field-memory/terms", json={"name": "fleet card sales"})
        assert dup.status_code == 409 and dup.json()["error"]["code"] == "TERM_EXISTS"
        mapped = client.post("/api/admin/field-memory/industry-terms",
                             json={"industry": "Energy & Utilities", "term": "Indian Oil Corporation", "kind": "employer"})
        assert mapped.status_code == 201 and mapped.json()["source"] == "admin"
