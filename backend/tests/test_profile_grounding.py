"""Corrections applied to LLM profile output using evidence from the resume text."""

import time

from app.profile_schemas import BONCProfileExtraction
from app.services.profile_grounding import _merge_split_names, ground_profile, same_phone_number

ROHAN_TEXT = """ROHAN KUMAR SHARMA
Backend Engineer
CONTACT
+91 90123 45678
rohan.k.example@mail.com
github.com/rohank-example
WORK EXPERIENCE
Senior Backend Engineer, ShipFast Logistics, Jaipur
Jan 2021 - Current | Full-time
Scaled order-tracking APIs to 2M requests/day for https://shipfast.example.com/track.
Software Engineer Intern, Paynest, Bengaluru
May 2017 - Jul 2017 | Internship
EDUCATION
M.Tech, BITS Pilani
2022 - Present
"""


def _profile(**sections) -> BONCProfileExtraction:
    return BONCProfileExtraction.model_validate(sections)


def test_three_part_name_split_from_heading_line():
    p = ground_profile(_profile(basic_details={"first_name": "Rohan", "last_name": "Kumar"}), ROHAN_TEXT)
    b = p.basic_details
    assert (b.first_name, b.middle_name, b.last_name) == ("Rohan", "Kumar", "Sharma")


def test_same_phone_number_ignores_formatting_and_country_prefix():
    for other in ("+91 90123 45678", "9012345678", "09012345678", "0091-90123-45678", "(+91) 901 234 5678"):
        assert same_phone_number("+91 90123 45678", other), other
    assert not same_phone_number("+91 90123 45678", "+91 90123 45679")
    assert not same_phone_number("+91 90123 45678", None)
    assert not same_phone_number(None, None)
    assert not same_phone_number("123", "123")  # too short to be a phone number


def test_alternate_phone_cleared_when_it_is_the_primary_number():
    phone = {"first_name": "Rohan", "alternate_phone_number": "+91 90123 45678"}
    p = ground_profile(_profile(basic_details=phone), ROHAN_TEXT, primary_phone="9012345678")
    assert p.basic_details.alternate_phone_number is None
    # A different primary number, or none at all, keeps the resume's number.
    p = ground_profile(_profile(basic_details=phone), ROHAN_TEXT, primary_phone="+91 99999 00000")
    assert p.basic_details.alternate_phone_number == "+91 90123 45678"
    p = ground_profile(_profile(basic_details=phone), ROHAN_TEXT)
    assert p.basic_details.alternate_phone_number == "+91 90123 45678"
    # Partials can arrive before any resume text is known; the check still applies.
    p = ground_profile(_profile(basic_details=phone), "", primary_phone="09012345678")
    assert p.basic_details.alternate_phone_number is None


def test_name_left_alone_without_matching_evidence():
    # The model's last name is not on the heading line: do not overwrite it.
    p = ground_profile(_profile(basic_details={"first_name": "Rohan", "last_name": "Verma"}), ROHAN_TEXT)
    assert (p.basic_details.middle_name, p.basic_details.last_name) == (None, "Verma")
    # No first name: never guess one from headings.
    p = ground_profile(_profile(basic_details={}), ROHAN_TEXT)
    assert p.basic_details.first_name is None
    # Already-correct names stay as the model wrote them.
    p = ground_profile(_profile(basic_details={"first_name": "Priya", "last_name": "Nair"}), "Priya Nair\nDesigner")
    assert (p.basic_details.first_name, p.basic_details.middle_name, p.basic_details.last_name) == ("Priya", None, "Nair")


def test_a_first_name_the_model_misspelt_is_taken_from_the_heading():
    """"Meeraz" for "MEERAJ" kept grounding from finding the heading, so its doubled last name
    ("Meeraz Valde Valde") was saved as the middle name."""
    text = "MEERAJ VALDE\nPune, Maharashtra | meeraj.v@example.com\nEDUCATION\nB.Com, Lakeview College"
    p = ground_profile(_profile(basic_details={"first_name": "Meeraz", "middle_name": "Valde", "last_name": "Valde"}), text)
    b = p.basic_details
    assert (b.first_name, b.middle_name, b.last_name) == ("Meeraj", None, "Valde")
    # Not close enough, or a different last name: not the same person's heading, left alone.
    p = ground_profile(_profile(basic_details={"first_name": "Mohit", "last_name": "Valde"}), text)
    assert p.basic_details.first_name == "Mohit"
    p = ground_profile(_profile(basic_details={"first_name": "Meeraz", "last_name": "Kale"}), text)
    assert p.basic_details.first_name == "Meeraz"


def test_a_middle_name_equal_to_the_last_name_is_dropped_unless_the_resume_repeats_it():
    two_cols = "Data Analyst | Tanvi Rao | tanvi.rao@example.com\nSKILLS\nSQL, Excel"  # no heading line
    p = ground_profile(_profile(basic_details={"first_name": "Tanvi", "middle_name": "Rao", "last_name": "Rao"}), two_cols)
    assert (p.basic_details.middle_name, p.basic_details.last_name) == (None, "Rao")
    # Initials written twice on the resume are the person's name.
    p = ground_profile(_profile(basic_details={"first_name": "Anvi", "middle_name": "K", "last_name": "K"}), "ANVI K K\nNurse")
    assert (p.basic_details.first_name, p.basic_details.middle_name, p.basic_details.last_name) == ("Anvi", "K", "K")
    p = ground_profile(_profile(basic_details={"first_name": "Anvi", "middle_name": "K.", "last_name": "K."}), "Name: Anvi K. K.\nNurse")
    assert p.basic_details.middle_name == "K."


def test_a_last_name_copied_from_the_first_name_is_left_empty():
    # A resume headed by one name only: the model repeats it as the surname.
    text = "KAVYA\nkavya.dev@example.com | +91 98000 00000\nSKILLS\nPython, SQL"
    p = ground_profile(_profile(basic_details={"first_name": "Kavya", "last_name": "Kavya"}), text)
    assert (p.basic_details.first_name, p.basic_details.middle_name, p.basic_details.last_name) == ("Kavya", None, None)
    # The surname the model put in the middle name becomes the last name.
    p = ground_profile(_profile(basic_details={"first_name": "Kavya", "middle_name": "Rao", "last_name": "KAVYA"}), text)
    assert (p.basic_details.middle_name, p.basic_details.last_name) == (None, "Rao")
    p = ground_profile(_profile(basic_details={"first_name": "Kavya", "middle_name": "Devi Rao", "last_name": "Kavya"}), text)
    assert (p.basic_details.middle_name, p.basic_details.last_name) == ("Devi", "Rao")
    # A name the resume itself writes twice is the person's name.
    p = ground_profile(_profile(basic_details={"first_name": "Lalit", "last_name": "Lalit"}), "LALIT LALIT\nDriver")
    assert p.basic_details.last_name == "Lalit"


def test_a_surname_taken_for_the_first_name_is_put_back_from_a_two_word_heading():
    # Heading "BRENNICK OSWIN": the model gave "Oswin | Oswin"; the heading has both names, first name first.
    text = "BRENNICK OSWIN\nbrennick.oswin@example.com | +91 98000 00000\nSKILLS\nPython, SQL"
    p = ground_profile(_profile(basic_details={"first_name": "Oswin", "last_name": "Oswin"}), text)
    assert (p.basic_details.first_name, p.basic_details.middle_name, p.basic_details.last_name) == ("Brennick", None, "Oswin")
    # Copied while the heading had the surname: the heading's second word is the last name.
    p = ground_profile(_profile(basic_details={"first_name": "Brennick", "last_name": "Brennick"}), text)
    assert (p.basic_details.first_name, p.basic_details.last_name) == ("Brennick", "Oswin")
    # An initial in the heading is no surname: left empty as before.
    p = ground_profile(_profile(basic_details={"first_name": "Oswin", "last_name": "Oswin"}), "B. OSWIN\nDriver")
    assert (p.basic_details.first_name, p.basic_details.last_name) == ("Oswin", None)


def test_a_letter_spaced_heading_is_joined_into_words():
    text = "R O W A N  E  T A L L I S\nrowan.tallis@example.com\nSKILLS\nPython"
    p = ground_profile(_profile(basic_details={"first_name": "R O W A N", "middle_name": "E", "last_name": "T A L L I S"}), text)
    assert (p.basic_details.first_name, p.basic_details.middle_name, p.basic_details.last_name) == ("Rowan", "E", "Tallis")
    # Initials stay initials: not the whole name is single letters, or too few of them.
    p = ground_profile(_profile(basic_details={"first_name": "K V S", "last_name": "Ramanath"}), "K V S RAMANATH\nDriver")
    assert (p.basic_details.first_name, p.basic_details.last_name) == ("K V S", "Ramanath")
    p = ground_profile(_profile(basic_details={"first_name": "A B", "middle_name": "C", "last_name": "D"}), "A B C D\nDriver")
    assert (p.basic_details.first_name, p.basic_details.last_name) == ("A B", "D")


def test_placeholder_link_repaired_and_missing_profiles_added():
    text = ROHAN_TEXT + "Portfolio: dribbble.com/rohan-designs\nlinkedin.com\n"
    p = ground_profile(
        _profile(networking={"social_links": [
            {"platform": "LinkedIn", "url": "https://.../rohank-example"},
            {"platform": "Website", "url": "https://.../nothing-like-this"},
        ]}),
        text,
    )
    links = [(s.platform, s.url) for s in p.networking.social_links]
    assert links == [
        ("GitHub", "https://github.com/rohank-example"),
        ("Website", "https://dribbble.com/rohan-designs"),
    ]
    # Email domains, company URLs and bare "linkedin.com" are not profiles.
    assert not any("mail.com" in u or "shipfast" in u for _, u in links)


def test_model_links_kept_and_deduplicated():
    p = ground_profile(
        _profile(networking={"social_links": [
            {"platform": "GitHub", "url": "https://www.github.com/rohank-example/"},
            {"platform": "GitHub", "url": "github.com/rohank-example"},
            {"platform": "Website", "url": "https://rohan.dev"},
        ]}),
        ROHAN_TEXT,
    )
    # Links found in the resume take its exact spelling; ones it does not contain (the model
    # invents "<name>.dev" or "linkedin.com/in/<name>" from the email) are dropped.
    assert [s.url for s in p.networking.social_links] == ["https://github.com/rohank-example"]
    text = ROHAN_TEXT + "Portfolio: rohan.dev\n"
    p = ground_profile(_profile(networking={"social_links": [{"platform": "Website", "url": "https://rohan.dev"}]}), text)
    assert [s.url for s in p.networking.social_links] == ["https://rohan.dev", "https://github.com/rohank-example"]


def test_ongoing_roles_and_studies_flagged_from_date_ranges():
    p = ground_profile(
        _profile(education_and_experience={
            "experience": [
                {"company_name": "ShipFast Logistics", "from_date": "Jan 2021"},
                {"company_name": "Paynest", "from_date": "May 2017"},
                {"company_name": "Codewave Labs", "from_date": "2018"},  # not in the text
            ],
            "education": [{"institute_name": "BITS Pilani", "from_date": "2022"}],
        }),
        ROHAN_TEXT,
    )
    exp = p.education_and_experience.experience
    assert [e.currently_working_here for e in exp] == [True, False, False]
    assert p.education_and_experience.education[0].currently_studying_here is True


def test_ended_role_with_to_date_is_not_flagged():
    p = ground_profile(
        _profile(education_and_experience={"experience": [
            {"company_name": "ShipFast Logistics", "from_date": "Jan 2021", "to_date": "Mar 2023"},
        ]}),
        ROHAN_TEXT,
    )
    assert p.education_and_experience.experience[0].currently_working_here is False


def test_only_the_entrys_own_date_range_counts():
    # Paynest's own range has ended; a later "2022 - Present" belongs to another section.
    text = "Paynest, Bengaluru\nMay 2017 - Jul 2017\nEDUCATION\nSome College\n2022 - Present\n"
    p = ground_profile(_profile(education_and_experience={"experience": [{"company_name": "Paynest"}]}), text)
    assert p.education_and_experience.experience[0].currently_working_here is False
    text = "Acme Corp\n08/2016 - 06/2018\nGlobex\n2019 – Present\n"
    p = ground_profile(_profile(education_and_experience={"experience": [{"company_name": "Acme Corp"}]}), text)
    assert p.education_and_experience.experience[0].currently_working_here is False


def test_misspelt_link_replaced_by_the_resumes_link_on_the_same_site():
    text = "Priya Nair\nlinkedin.com/in/priya-nair-example\n"
    p = ground_profile(
        _profile(networking={"social_links": [{"platform": "LinkedIn", "url": "https://linkedin.com/in/prinya-nair-example"}]}),
        text,
    )
    assert [s.url for s in p.networking.social_links] == ["https://linkedin.com/in/priya-nair-example"]


WORK_TEXT = """SKILLS
Python, Django, PostgreSQL, Six Sigma
TOOLS Jira, Git
LANGUAGES English (fluent), Hindi (native)
CERTIFICATIONS AWS Certified Solutions Architect - Associate (2023)
EXPERIENCE
ShipFast Logistics - Senior Backend Engineer
Scaled order-tracking APIs to 2M requests/day.
Cut cloud spend by 30% with autoscaling.
Paynest - Intern
Built reconciliation scripts for UPI transactions.
"""


def test_key_outcomes_keep_only_the_roles_own_bullets():
    p = ground_profile(
        _profile(education_and_experience={"experience": [
            {"company_name": "ShipFast Logistics", "key_outcomes":
                "• Scaled order-tracking APIs to 2M requests/day.\n"
                "• Built reconciliation scripts for UPI transactions.\n"  # belongs to Paynest
                "• Collaborated with stakeholders to ensure delivery excellence\n"  # invented filler
                "- Cut cloud spend by 30% with autoscaling"},
            {"company_name": "Paynest", "key_outcomes": "• Built reconciliation scripts for UPI transactions."},
            {"company_name": "Not In Resume Ltd", "key_outcomes": "• Something"},
        ]}),
        WORK_TEXT,
    )
    exp = p.education_and_experience.experience
    # Read from the role's own lines in the resume: no bullet from Paynest, no invented filler.
    assert exp[0].key_outcomes == "• Scaled order-tracking APIs to 2M requests/day.\n• Cut cloud spend by 30% with autoscaling."
    assert exp[1].key_outcomes == "• Built reconciliation scripts for UPI transactions."
    assert exp[2].key_outcomes is None


def test_skills_tools_languages_and_certifications_must_appear_in_resume():
    p = ground_profile(
        _profile(
            education_and_experience={
                "skills": ["Python", "Kubernetes", "Django", "PostgreSQL", "Leadership", "Six Sigma", "C"],
                "tools": ["Jira", "Confluence", "git"],
                "languages": ["English", "French", "Python", {"language": "Hindi", "proficiency": "native"}],
                "certifications": ["AWS Certified Solutions Architect Associate", "PMP"],
            },
            career_preferences={"target_roles": ["Senior Backend Engineer", "Chief Executive Officer"]},
        ),
        WORK_TEXT,
    )
    ee = p.education_and_experience
    # Invented primary skills are dropped and secondary skills move up to keep five.
    assert [s.name for s in ee.skills.primary] == ["Python", "Django", "PostgreSQL", "Six Sigma", "C"]
    assert ee.skills.secondary == []
    assert ee.tools == ["Jira", "git"]
    assert [(lang.language, lang.proficiency) for lang in ee.languages] == [("English", None), ("Hindi", "Native / Bilingual")]
    assert [c.name for c in ee.certifications] == ["AWS Certified Solutions Architect Associate"]
    assert p.career_preferences.target_roles == ["Senior Backend Engineer"]


def test_middle_initial_expanded_from_heading():
    p = ground_profile(_profile(basic_details={"first_name": "Meera", "middle_name": "A", "last_name": "Iyer"}), "Meera Anand Iyer\nOperations Leader")
    assert (p.basic_details.first_name, p.basic_details.middle_name, p.basic_details.last_name) == ("Meera", "Anand", "Iyer")


def test_split_skill_rejoined_only_when_written_as_one_phrase():
    text = "SKILLS\nSix Sigma, Agentic AI Workflows, KPI Reporting\nPython\nDjango\n"
    p = ground_profile(
        _profile(education_and_experience={"skills": ["Six Sigma", "Agentic AI", "Workflows", "KPI Reporting", "Python", "Django"]}),
        text,
    )
    s = p.education_and_experience.skills
    assert [x.name for x in s.primary] == ["Six Sigma", "Agentic AI Workflows", "KPI Reporting", "Python", "Django"]
    assert s.secondary == []


def test_certification_issuer_suffix_and_no_expiry():
    text = "CERTIFICATIONS\nLean Six Sigma Black Belt - ASQ (2019, no expiry)\nPMP - Project Management Institute (expires Mar 2025)\n"
    p = ground_profile(
        _profile(education_and_experience={"certifications": [
            {"name": "Lean Six Sigma Black Belt - ASQ", "issuer": "ASQ", "issue_date": "2019"},
            {"name": "PMP - Project Management Institute", "issuer": "Project Management Institute"},
        ]}),
        text,
    )
    certs = p.education_and_experience.certifications
    assert [(c.name, c.does_not_expire) for c in certs] == [("Lean Six Sigma Black Belt", True), ("PMP", False)]



def test_skill_split_by_a_wrapped_list_line_is_rejoined():
    # A comma list long enough to hit the page width, wrapped mid-skill.
    text = "SKILLS\nKPI Reporting, Supply Chain Management, Vendor Management, Agentic AI\nWorkflows\nTOOLS\nSAP\n"
    p = ground_profile(
        _profile(education_and_experience={"skills": ["KPI Reporting", "Agentic AI", "Workflows", "Supply Chain Management"]}), text
    )
    names = [x.name for x in p.education_and_experience.skills.primary]
    # The skills line also tops up the model's short list, without re-adding the split pieces.
    assert names == ["KPI Reporting", "Agentic AI Workflows", "Supply Chain Management", "Vendor Management"]


SECTIONS_TEXT = """ANITA DESAI
Summary
Skilled in production support, troubleshooting, bug fixing and requirement analysis.
Technical Skills
Languages: C#, JavaScript, SQL
Frameworks & Technologies: ASP.NET MVC, Entity Framework,
ADO.NET, jQuery
Developer Tools: Visual Studio, Git, IIS
LLM APIs (OpenAI, LangChain), Delivered secure, fixed bugs
Domains:
Banking, Health Care
PROFESSIONAL EXPERIENCE
Acme Softech, Pune
Software Engineer | Jan 2021 - Present
Built a billing portal.
Technologies: React, Node.js
Language Known
English, Hindi (native), Python
"""


def test_skills_tools_and_languages_read_from_sections_when_the_model_skips_them():
    p = ground_profile(
        _profile(education_and_experience={"experience": [{"company_name": "Acme Softech", "location": "Pune"}]}),
        SECTIONS_TEXT,
    )
    ee = p.education_and_experience
    skills = [s.name for s in ee.skills.primary + ee.skills.secondary]
    assert skills == ["C#", "JavaScript", "SQL", "LLM APIs (OpenAI, LangChain)"]
    assert ee.tools == ["ASP.NET MVC", "Entity Framework", "ADO.NET", "jQuery", "Visual Studio", "Git", "IIS", "React", "Node.js"]
    assert ee.sub_domains == ["Banking", "Health Care"]
    assert [(lang.language, lang.proficiency) for lang in ee.languages] == [("English", None), ("Hindi", "Native / Bilingual")]


def test_section_fallback_never_overrides_the_models_lists():
    p = ground_profile(
        _profile(education_and_experience={
            "skills": [{"name": "SQL", "proficiency": 8}, "JavaScript", "C#", "Node.js", "Python"],
            "tools": ["Git"], "languages": ["English"],
        }),
        SECTIONS_TEXT + "Python\n",
    )
    ee = p.education_and_experience
    assert [s.name for s in ee.skills.primary] == ["SQL", "JavaScript", "C#", "Node.js", "Python"]
    assert ee.skills.secondary == []
    assert ee.tools == ["Git"]
    assert [lang.language for lang in ee.languages] == ["English"]


def test_renamed_or_misplaced_list_keys_are_accepted():
    p = _profile(
        education_and_experience={"technical_skills": ["Python"], "languages_known": ["English", "Hindi"]},
        personal_details={"certificates": ["PMP"]},
    )
    ee = p.education_and_experience
    assert [s.name for s in ee.skills.primary] == ["Python"]
    assert [lang.language for lang in ee.languages] == ["English", "Hindi"]
    assert [c.name for c in ee.certifications] == ["PMP"]


def test_sparse_model_skills_topped_up_from_the_skills_section():
    p = ground_profile(_profile(education_and_experience={"skills": [{"name": "SQL", "proficiency": 8}]}), SECTIONS_TEXT)
    skills = p.education_and_experience.skills.primary
    assert [(s.name, s.proficiency) for s in skills] == [("SQL", 8), ("C#", None), ("JavaScript", None), ("LLM APIs (OpenAI, LangChain)", None)]


MEERA_TEXT = """MEERA JOSHI
.Net Developer
EDUCATION
B.E. (Computer) from Pune University (2012) - 72%
10+2 from Maharashtra Board (2008) - 81%
10th from Maharashtra Board (2006) - 85%
CONTACT DETAILS
ADDRESS : 12 HILL VIEW, COLLEGE ROAD, NASHIK (MAHARASHTRA) -422005
WORK EXPERIENCE
Brightsoft Pvt Ltd / Remote / (May 2022 - Current)
• Designation - Software Developer
Codeline Ltd / Nashik / (Jun 2016 - Apr 2022)
Junior Developer
Webcraft Labs / Mumbai / (Jan 2015 - Jun 2015)
Web Developer Intern
TRAINING & CERTIFICATION:
Skillup Academy (Jan 2022 - Mar 2022) - .Net Full Stack Development
Nimbus Infotech (45 days) - .Net Industrial training (During College)
AWS Developer Associate (2023) - Amazon
SKILLS
.Net, C#, MVC, WebAPI, SQL, .Net Core, JavaScript, jQuery, HTML, Ado.Net
LANGUAGE PROFICIENCY:
Hindi, English (Fluent), Marathi
"""

MEERA_MODEL = {
    "basic_details": {"first_name": "Meera", "last_name": "Joshi",
                      "primary_address": {"city": "Nashik", "state": "Maharashtra"}},
    "education_and_experience": {
        "education": [
            {"institute_name": "Pune University", "degree": "B.E. (Computer)", "field_of_study": "Computer",
             "location": "Nashik (MAHARASHTRA)", "from_date": "2012"},
            {"institute_name": "Maharashtra Board", "degree": "10+2", "field_of_study": "Computer",
             "location": "Nashik (MAHARASHTRA)", "from_date": "2008"},
        ],
        "experience": [
            {"company_name": "Brightsoft Pvt Ltd", "designation": "Software Developer", "location": "Nashik",
             "from_date": "May 2022", "to_date": "Current"},
            {"company_name": "Codeline Ltd", "designation": "Junior Developer", "location": "Nashik",
             "from_date": "Jun 2016", "to_date": "Apr 2022"},
            {"company_name": "Webcraft Labs", "designation": "Web Developer Intern", "location": "Mumbai",
             "from_date": "Jan 2015", "to_date": "Jun 2015"},
        ],
        "skills": [".Net", "C#", "MVC", "WebAPI", "SQL", ".Net Core", "JavaScript", "jQuery", "HTML", "Ado.Net"],
        "languages": [{"language": "Hindi", "proficiency": "Native"}, {"language": "English", "proficiency": "Fluent"}],
        "certifications": [
            {"name": "Skillup Academy (Jan 2022 - Mar 2022) - .Net Full Stack Development"},
            {"name": "Nimbus Infotech (45 days) - .Net Industrial training (During College)"},
            {"name": "AWS Developer Associate (2023) - Amazon"},
        ],
    },
}


def test_frameworks_in_a_single_skills_list_move_to_tools():
    ee = ground_profile(_profile(**MEERA_MODEL), MEERA_TEXT).education_and_experience
    assert [s.name for s in ee.skills.primary] == [".Net", "C#", "MVC", "WebAPI", "SQL"]
    assert [s.name for s in ee.skills.secondary] == ["JavaScript", "HTML"]
    assert ee.tools == [".Net Core", "jQuery", "Ado.Net"]


def test_certification_provider_and_period_split_out_of_the_name():
    certs = ground_profile(_profile(**MEERA_MODEL), MEERA_TEXT).education_and_experience.certifications
    assert [(c.name, c.issuer, c.issue_date) for c in certs] == [
        (".Net Full Stack Development", "Skillup Academy", "Mar 2022"),
        (".Net Industrial training (During College)", "Nimbus Infotech", None),
        ("AWS Developer Associate", "Amazon", "2023"),
    ]
    # The model sometimes fills the issuer but still leaves the whole line in the name.
    model = {"education_and_experience": {"certifications": [
        {"name": "Skillup Academy (Jan 2022 - Mar 2022) - .Net Full Stack Development", "issuer": "Skillup Academy"},
        {"name": "Nimbus Infotech (45 days) - .Net Industrial training (During College)", "issuer": "Other Org"},
    ]}}
    certs = ground_profile(_profile(**model), MEERA_TEXT).education_and_experience.certifications
    assert [(c.name, c.issuer, c.issue_date) for c in certs] == [
        (".Net Full Stack Development", "Skillup Academy", "Mar 2022"),
        ("Nimbus Infotech (45 days) - .Net Industrial training (During College)", "Other Org", None),
    ]


def test_home_city_copied_onto_entries_is_removed():
    ee = ground_profile(_profile(**MEERA_MODEL), MEERA_TEXT).education_and_experience
    assert [e.location for e in ee.education] == [None, None, None]
    # Remote is written on the role's own line; Nashik really is Codeline's city; Mumbai is not home.
    assert [e.location for e in ee.experience] == ["Remote", "Nashik", "Mumbai"]


def test_school_stream_passing_year_employment_type_and_language_level():
    ee = ground_profile(_profile(**MEERA_MODEL), MEERA_TEXT).education_and_experience
    # A school entry does not inherit the degree's field; a lone year is the passing year.
    # The 10th row the model skipped is read from the education section.
    assert [(e.degree, e.field_of_study, e.from_date, e.to_date) for e in ee.education] == [
        ("B.E. (Computer)", "Computer", None, "2012"), ("10+2", None, None, "2008"), ("10th", None, None, "2006"),
    ]
    assert (ee.education[2].institute_name, ee.education[2].description) == ("Maharashtra Board", "85%")
    assert [e.employment_type for e in ee.experience] == [None, None, "Internship"]
    assert ee.experience[0].currently_working_here is True
    # "Native" is never written for Hindi; "Fluent" is for English.
    assert [(lang.language, lang.proficiency) for lang in ee.languages] == [("Hindi", None), ("English", "Fluent")]


def test_education_date_range_is_not_treated_as_a_passing_year():
    text = "EDUCATION\nM.Tech, BITS Pilani\n2018 - 2020\n"
    model = {"education_and_experience": {"education": [{"institute_name": "BITS Pilani", "from_date": "2018"}]}}
    edu = ground_profile(_profile(**model), text).education_and_experience.education[0]
    assert (edu.from_date, edu.to_date) == ("2018", None)


SUBLABEL_TEXT = """KIRAN RAO
CORE SKILLS

Languages & Data
C#, VB.NET, SQL Server, SSIS

Frameworks
ASP.NET MVC, DevExpress, Web API

Practices
Agile/Scrum, Team Leadership, Mentoring

CERTIFICATIONS
• Azure Developer Associate
PROFESSIONAL EXPERIENCE
Senior Software Developer | Acme Pvt. Ltd. Mar 2024 – Present
LANGUAGES
English — Fluent | Hindi — Native
"""


def test_skill_sub_headings_on_their_own_line_are_read_as_labels():
    model = {"education_and_experience": {"experience": [{"company_name": "Acme Pvt. Ltd.", "designation": "Senior Software Developer"}]}}
    ee = ground_profile(_profile(**model), SUBLABEL_TEXT).education_and_experience
    skills = [s.name for s in ee.skills.primary + ee.skills.secondary]
    assert skills == ["C#", "VB.NET", "SQL Server", "SSIS", "Agile/Scrum", "Team Leadership", "Mentoring"]
    assert ee.tools == ["ASP.NET MVC", "DevExpress", "Web API"]
    assert [(lang.language, lang.proficiency) for lang in ee.languages] == [("English", "Fluent"), ("Hindi", "Native / Bilingual")]
    # A software role with a technical skill set gets an industry when the model gave none.
    assert ee.industry_clusters == ["Technology & Software"]


def test_languages_returned_as_a_mapping_are_kept():
    ee = _profile(languages={"English": "Fluent", "Hindi": "Native"}).education_and_experience
    assert [(lang.language, lang.proficiency) for lang in ee.languages] == [("English", "Fluent"), ("Hindi", "Native / Bilingual")]


def test_sub_domains_are_niches_not_skills():
    text = "SKILLS\nPython, SQL, Pandas\nDomains: Payments, Data Analytics\n"
    model = {"education_and_experience": {
        "skills": ["Python", "SQL"], "tools": ["Pandas"],
        "sub_domains": ["Payments", "Python", "SQL", "Pandas", "Data Analytics"],
    }}
    ee = ground_profile(_profile(**model), text).education_and_experience
    assert ee.sub_domains == ["Payments", "Data Analytics"]
    assert ee.industry_clusters == []  # no software role named: the industry is not guessed


def test_middle_name_missing_from_the_heading_line_is_dropped():
    text = "HIMA DESAI\n.Net Developer\nEMAIL: HIMA_JOSHI@EXAMPLE.COM\n"
    p = ground_profile(_profile(basic_details={"first_name": "Hima", "middle_name": "Joshi", "last_name": "Desai"}), text)
    b = p.basic_details
    assert (b.first_name, b.middle_name, b.last_name) == ("Hima", None, "Desai")


ROLES_TEXT = """WORK EXPERIENCE
Brightsoft Pvt Ltd / Remote / (May 2022 - Current)
• Designation – Consultant (Software Developer)
• Project – Atlas - a reporting portal that gives managers self-service
analytics across the organisation. (ASP.NET & SQL)
• Contribution – Reduced report load time by 40% by rewriting the
SQL layer
Codeline Ltd / Pune / (Jun 2016 - Apr 2022)
• Designation - Software Developer
• Client Name - Northwind
• Responsibility - Analysis, Design, Development and Testing
• Contribution – created and updated modules for tagging and hatching
EDUCATION
B.E. from Pune University (2016)
"""


def test_role_description_and_outcomes_are_read_from_the_roles_own_lines():
    # The model is no longer asked for these: they come from each role's own lines.
    model = {"education_and_experience": {"experience": [
        {"company_name": "Brightsoft Pvt Ltd", "designation": "Consultant (Software Developer)"},
        {"company_name": "Codeline Ltd", "designation": "Software Developer"},
    ]}}
    exp = ground_profile(_profile(**model), ROLES_TEXT).education_and_experience.experience
    # Wrapped lines are joined, "Designation –" lines dropped, and a measured result is the outcome.
    assert exp[0].key_outcomes == "• Contribution – Reduced report load time by 40% by rewriting the SQL layer"
    # The description keeps every bullet, outcomes too: BONC saves only a job's description.
    assert exp[0].description == (
        "Project – Atlas - a reporting portal that gives managers self-service analytics across the organisation. (ASP.NET & SQL)\n"
        "Contribution – Reduced report load time by 40% by rewriting the SQL layer"
    )
    # Another role's title inside a bullet does not end the role; duties stay in the description.
    assert exp[1].key_outcomes == "• Contribution – created and updated modules for tagging and hatching"
    assert exp[1].description == (
        "Client Name - Northwind\nResponsibility - Analysis, Design, Development and Testing\n"
        "Contribution – created and updated modules for tagging and hatching"
    )


def test_autofill_fills_at_most_six_secondary_skills():
    # Product decision: autofill stops at 5 primary + 6 secondary; the user adds the rest by hand.
    names = ["Python", "SQL", "Java", "C#", "Go", "Kotlin", "Swift", "Ruby", "PHP", "Rust", "Scala", "Perl", "Dart"]
    text = "SKILLS\n" + ", ".join(names) + "\n"
    ee = ground_profile(_profile(education_and_experience={"skills": names}), text).education_and_experience
    assert [s.name for s in ee.skills.primary] == names[:5]
    assert [s.name for s in ee.skills.secondary] == names[5:11]


def test_certificate_dates_need_their_own_line_and_a_course_is_issued_at_its_end():
    model = {"education_and_experience": {"certifications": [
        {"name": ".Net Full Stack Development", "issuer": "Skillup Academy", "issue_date": "Jan 2022"},  # the period's start
        {"name": ".Net Industrial training", "issuer": "Nimbus Infotech", "issue_date": "Jan 2022"},  # copied, no date on its line
        {"name": "AWS Developer Associate", "issuer": "Amazon"},  # dated "(2023)" on its line
    ]}}
    certs = ground_profile(_profile(**model), MEERA_TEXT).education_and_experience.certifications
    assert [c.issue_date for c in certs] == ["Mar 2022", None, "2023"]


def test_employment_type_stated_on_the_role_overrides_the_models_default():
    model = {"education_and_experience": {"experience": [
        {"company_name": "Codeline Ltd", "designation": "Junior Developer", "employment_type": "Full-time"},
        {"company_name": "Webcraft Labs", "designation": "Web Developer Intern", "employment_type": "Full-time"},
    ]}}
    exp = ground_profile(_profile(**model), MEERA_TEXT).education_and_experience.experience
    # Nothing on Codeline's lines contradicts the model; "Intern" in Webcraft's title does.
    assert [e.employment_type for e in exp] == ["Full-time", "Internship"]


def test_profession_from_title_line_else_current_role():
    text = "## Ilze Berzkalne\n\n## Software Tester\n\nilze@example.com · +1 555-0167\n"
    p = ground_profile(_profile(basic_details={"first_name": "Ilze", "last_name": "Berzkalne"}), text)
    assert p.networking.profession == "Software Tester"
    # A contact line under the name is not a title: use the current role instead.
    p = ground_profile(
        _profile(
            basic_details={"first_name": "Rohan", "last_name": "Sharma"},
            education_and_experience={"experience": [
                {"company_name": "Paynest", "designation": "Intern", "to_date": "2017"},
                {"company_name": "ShipFast", "designation": "Senior Backend Engineer", "to_date": "Present"},
            ]},
        ),
        "Rohan Sharma\n+91 90123 45678 | Jaipur\n",
    )
    assert p.networking.profession == "Senior Backend Engineer"
    # The model's own value is kept.
    p = ground_profile(_profile(networking={"profession": "Designer"}, basic_details={"first_name": "Ilze"}), text)
    assert p.networking.profession == "Designer"


def test_work_modes_only_from_a_stated_preference():
    prefs = "Languages\nEnglish\nPreferences\nRemote, Hybrid · Part-time\nSummary\nTester."
    p = ground_profile(_profile(basic_details={"first_name": "Ilze"}), prefs)
    assert p.career_preferences.work_modes == ["Remote", "Hybrid"]
    assert p.career_preferences.work_mode == "Remote"
    p = ground_profile(_profile(basic_details={"first_name": "Ilze"}), "Work mode: On-site\n")
    assert p.career_preferences.work_modes == ["On-Site"]
    # A job located "Remote" is not a preference.
    p = ground_profile(_profile(basic_details={"first_name": "Ilze"}), "Experience\nQA Engineer, Acme\nRemote\n2021 - 2023\n")
    assert p.career_preferences.work_modes == []


def test_company_name_rejoined_across_wrapped_ocr_table_cells():
    text = (
        "| EXPERIENCE | | SKILLS |\n|---|\n"
        "| Senior Database Administrator — Baltic | Dec 2023 - Jan | • Docker |\n"
        "| Vault Data Services | 2026 | • Gitlab |\n"
        "| Cloud Platform Engineer \\ Halberstadt | | Dec 2023 - Jan |\n|---|\n| Datawerk | | 2025 |\n"
    )
    p = ground_profile(_profile(education_and_experience={"experience": [
        {"company_name": "Vault Data Services", "designation": "Senior Database Administrator"},
        {"company_name": "Datawerk", "designation": "Cloud Platform Engineer"},
    ]}), text)
    assert [e.company_name for e in p.education_and_experience.experience] == [
        "Baltic Vault Data Services", "Halberstadt Datawerk",
    ]


def test_email_written_as_link_is_dropped():
    p = ground_profile(_profile(networking={"social_links": [{"platform": "Website", "url": "https://roscoe.h@example.com"}]}), "Roscoe\nroscoe.h@example.com")
    assert p.networking.social_links == []


def test_merging_split_skills_is_fast_on_words_spaced_out_like_a_pdf_table():
    # Twelve words 30 spaces apart, then not the next skill: the old gap pattern backtracked 31^12 ways.
    words = [f"word{i}" for i in range(12)]
    text = (" " * 30).join(words) + " " * 30 + "end\n"
    t0 = time.perf_counter()
    assert _merge_split_names([" ".join(words), "zzz"], text) == [" ".join(words), "zzz"]
    assert _merge_split_names(["word0", "word1"], text) == ["word0 word1"]  # still joined across spaces
    assert time.perf_counter() - t0 < 1.0


def test_a_template_placeholder_link_is_dropped_not_a_crash():
    # urlparse rejects "https://[Add Link]" (ValueError): the whole resume failed as INTERNAL_ERROR.
    text = "Corwin Ashdale\nLinkedIn: [Add Link]\ngithub.com/cashdale\n"
    p = ground_profile(_profile(networking={"social_links": [
        {"platform": "LinkedIn", "url": "[Add Link]"},
        {"platform": "Website", "url": "https://[Add Link]"},
        {"platform": "GitHub", "url": "https://github.com/cashdale"},
    ]}), text)
    assert [l.url for l in p.networking.social_links] == ["https://github.com/cashdale"]


def test_links_not_in_the_resume_are_dropped():
    text = "Nathaniel Pemberton\nnathaniel.pemberton@example.com\ngithub.com/npemberton\n"
    p = ground_profile(_profile(networking={"social_links": [
        {"platform": "LinkedIn", "url": "https://www.linkedin.com/in/nathaniel-pemberton"},  # invented
        {"platform": "Website", "url": "https://nathaniel-pemberton.com"},  # invented
        {"platform": "GitHub", "url": "https://github.com/npemberton"},
    ]}), text)
    assert [l.url for l in p.networking.social_links] == ["https://github.com/npemberton"]


def test_work_modes_in_ocr_table_cells_and_with_trailing_terms():
    p = ground_profile(_profile(), "PREFERENCES\n\n| Hybrid · Part-time · Project- |\n|---|\n| based |\n")
    assert p.career_preferences.work_modes == ["Hybrid"]
    p = ground_profile(_profile(), "PREFERENCES\n\nRemote Permanent\n\n## HOBBIES\n")
    assert p.career_preferences.work_modes == ["Remote"]


def test_projects_listed_as_jobs_and_type_as_title_are_fixed():
    text = (
        "EXPERIENCE\n\nWhiteCore Consulting JUNE 2023 – PRESENT\n\n"
        "PROJECTS\nFINTRIX\nTracks expenses.\nTRUSTLEDGER\nA ledger app.\n\nEDUCATION\nBITS Pilani\n"
    )
    p = ground_profile(_profile(education_and_experience={"experience": [
        {"company_name": "WhiteCore Consulting", "designation": "Full-time", "from_date": "JUNE 2023", "to_date": "Present"},
        {"company_name": "TRUSTLEDGER", "designation": "Full-time", "from_date": "JUNE 2023"},
    ]}), text)
    exp = p.education_and_experience.experience
    assert [(e.company_name, e.designation, e.employment_type) for e in exp] == [("WhiteCore Consulting", None, "Full-time")]


def test_company_spelling_taken_from_the_resume():
    text = "Experience\nDot NET Developer Devlabs Alliance\nJan 2020 - Mar 2021\nEducation\nAmity University\n"
    p = ground_profile(_profile(education_and_experience={
        "experience": [{"company_name": "Dowlabs Alliance", "designation": "Dot NET Developer"}],
        "education": [{"institute_name": "Amity Universty"}],
    }), text)
    ee = p.education_and_experience
    assert ee.experience[0].company_name == "Devlabs Alliance"
    assert ee.education[0].institute_name == "Amity University"
    # Nothing close enough in the text: the model's spelling stays.
    p = ground_profile(_profile(education_and_experience={"experience": [{"company_name": "Zenith Labs"}]}), text)
    assert p.education_and_experience.experience[0].company_name == "Zenith Labs"


def test_address_from_the_contact_line():
    cases = {
        "NEHA S\nFull Stack Developer: C# | : Coimbatore, Tamil Nadu :+91 9000022222 | :m@example.com\n":
            {"city": "Coimbatore", "state": "Tamil Nadu", "country": "India"},
        "VIKRAM R\n+91 9000033333 | k@example.com | Coimbatore, India | github.com/x\n":
            {"city": "Coimbatore", "state": None, "country": "India"},
        "Sneha K\nAurangabad, MH, India | +91 9000044444\n":
            {"city": "Aurangabad", "state": "Maharashtra", "country": "India"},
        "Rahul Bedi\nrahul@example.com 9000055555 | Mohali, Punjab, 160055\n":
            {"city": "Mohali", "state": "Punjab", "country": "India", "pincode": "160055"},
    }
    for text, want in cases.items():
        # The model put the city in the street field and wrote the state abbreviation.
        p = ground_profile(_profile(basic_details={"primary_address": {"street_area_locality": "Aurangabad", "state": "MH"}}
                                    if "Aurangabad" in text else {}), text)
        a = p.basic_details.primary_address
        assert {k: getattr(a, k) for k in want} == want, text
        assert a.street_area_locality is None
    # A skills line is not a place; a different city the model read is kept.
    p = ground_profile(_profile(), "Ravi\nSkills: Python, Django\n")
    assert p.basic_details.primary_address.city is None
    p = ground_profile(_profile(basic_details={"primary_address": {"city": "Pune"}}), "Ravi\nNoida, Uttar Pradesh\n")
    assert p.basic_details.primary_address.city == "Pune"


def test_project_sub_label_inside_a_job_is_not_a_projects_section():
    text = (
        "WORK EXPERIENCE\nSr. Developer Absolute ERP\n07/2024 - Present\nProject\nERP modules.\n"
        "SKILLS\nC#\nSoftware Engineer Code Aspire\n2019 - 2021\nProject\nA CRM.\nEDUCATION\nAKTU\n"
    )
    p = ground_profile(_profile(education_and_experience={"experience": [
        {"company_name": "Absolute ERP", "designation": "Sr. Developer"},
        {"company_name": "Code Aspire", "designation": "Software Engineer"},
    ]}), text)
    assert [e.company_name for e in p.education_and_experience.experience] == ["Absolute ERP", "Code Aspire"]


def test_job_profile_grounding_experience_fresher_notice_and_roles():
    experienced_text = (
        "Maya Rao\n"
        "Senior Analyst | Bengaluru, Karnataka\n"
        "https://linkedin.com/in/maya-rao\n"
        "6.5 years of experience in analytics.\n"
        "Notice Period: 30 days | Open to relocate\n"
        "Target roles: Product Analyst, Senior Data Analyst\n"
        "Preferred locations: Bengaluru, Pune\n"
        "EXPERIENCE\n"
        "Acme Pvt Ltd - Senior Analyst (Jan 2022 - Present)\n"
        "• Reduced turnaround time by 35% across 3 dark stores.\n"
    )
    p = ground_profile(
        _profile(
            basic_details={"first_name": "Maya", "last_name": "Rao"},
            education_and_experience={
                "experience": [{"company_name": "Acme Pvt Ltd", "designation": "Senior Analyst", "from_date": "Jan 2022", "to_date": "Present"}],
            },
        ),
        experienced_text,
    )
    jp = p.job_profile
    assert jp.is_fresher is False
    assert jp.total_experience_years == 6.5
    assert (jp.current_company, jp.current_designation) == ("Acme Pvt Ltd", "Senior Analyst")
    assert (jp.notice_period_value, jp.notice_period_unit) == (30, "Days")
    assert jp.open_to_relocation is True
    assert jp.target_roles == ["Product Analyst", "Senior Data Analyst"]
    assert jp.preferred_locations == ["Bengaluru", "Pune"]
    assert jp.linkedin_url == "https://linkedin.com/in/maya-rao"
    assert jp.key_outcomes == ["At Acme Pvt Ltd (Senior Analyst): Reduced turnaround time by 35% across 3 dark stores."]

    fresher_text = (
        "Riya Sen\n"
        "Entry-level B.Tech Computer Science graduate. Immediate joiner.\n"
        "EDUCATION\n"
        "NIT Trichy - B.Tech (2022 - 2026)\n"
    )
    pf = ground_profile(
        _profile(
            basic_details={"first_name": "Riya", "last_name": "Sen"},
            education_and_experience={"education": [{"institute_name": "NIT Trichy", "degree": "B.Tech"}]},
        ),
        fresher_text,
    )
    assert pf.job_profile.is_fresher is True
    assert pf.job_profile.total_experience_years == 0.0
    assert pf.job_profile.join_immediately is True


def test_bare_profile_domain_links_dropped_and_experience_years_estimated():
    from app.services.profile_extractor import _clean_hyperlink

    assert _clean_hyperlink("https://linkedin.com/") is None
    assert _clean_hyperlink("https://github.com/") is None
    assert _clean_hyperlink("https://www.linkedin.com/in/jane-doe") == "https://www.linkedin.com/in/jane-doe"

    text = (
        "Jane Doe\n"
        "https://linkedin.com/\n"
        "EXPERIENCE\n"
        "Beta Corp - Senior Developer (Jan 2022 - Dec 2023)\n"
        "Alpha Corp - Developer (Jan 2020 - Jun 2022)\n"  # overlaps Jan-Jun 2022 with Beta Corp
        "Gamma Labs - Intern (May 2019 - Aug 2019)\n"     # internship excluded
    )
    p = ground_profile(
        _profile(
            networking={"social_links": [{"platform": "LinkedIn", "url": "https://linkedin.com/"}]},
            education_and_experience={
                "experience": [
                    {"company_name": "Beta Corp", "designation": "Senior Developer", "from_date": "Jan 2022", "to_date": "Dec 2023"},
                    {"company_name": "Alpha Corp", "designation": "Developer", "from_date": "Jan 2020", "to_date": "Jun 2022"},
                    {"company_name": "Gamma Labs", "designation": "Intern", "employment_type": "Internship", "from_date": "May 2019", "to_date": "Aug 2019"},
                ]
            },
        ),
        text,
    )
    assert p.networking.social_links == []
    assert p.job_profile.linkedin_url is None
    # Jan 2020 - Dec 2023 inclusive = 48 months = 4.0 years (overlap not double-counted, intern excluded)
    assert p.job_profile.total_experience_years == 4.0


def test_job_profile_outcomes_include_where_each_contribution_applied():
    model = {"education_and_experience": {"experience": [
        {"company_name": "Brightsoft Pvt Ltd", "designation": "Consultant (Software Developer)"},
        {"company_name": "Codeline Ltd", "designation": "Software Developer"},
    ]}}
    grounded = ground_profile(_profile(**model), ROLES_TEXT)
    assert grounded.job_profile.key_outcomes == [
        "At Brightsoft Pvt Ltd (Atlas): Reduced report load time by 40% by rewriting the SQL layer",
        "At Codeline Ltd (Northwind): Created and updated modules for tagging and hatching",
    ]


# --- slips of smaller models on scrambled (two-column, scanned) resumes ---------------------

AJAY_TEXT = """Ajay Kuiry
Mobile: +91 9123838162/8768114913
PROJECT EXPERIENCE
HCL Tech Dec 05 2022
Project 1: CVRP
Client : HCL Tech Nov 23 to ...
Chetu India Pvt Ltd June 29 2021
Project 1: HOAst-REAL Jan 21 to Jun 21
Client : CINC Systems
Description:
HOAst-REAL is the e-voting platform that is fully integrated into community association solution.
Ajay Kuiry 1
GLA University 29th Jan 2019
Project 1: GLA University ERP System
PERSONAL DETAILS
Permanent Address: vill-Hensla,P.O-Karmadih,Dist-Purulia,Pin-723212 ,West Bengal
"""


def test_two_numbers_a_client_as_employer_and_a_state_as_country_are_corrected():
    model = {
        "basic_details": {"first_name": "Ajay", "last_name": "Kuiry", "alternate_phone_number": "+91 9123838162/8768114913",
                          "primary_address": {"street_area_locality": "vill-Hensla", "country": "West Bengal",
                                              "state": "Purulia", "city": "Karmadih"}},
        "education_and_experience": {"experience": [
            {"company_name": "HCL Technologies", "designation": "Senior Software Engineer", "from_date": "Dec 05 2022"},
            {"company_name": "CINC Systems", "designation": "Client (HOAst-REAL Project)", "from_date": "Jan 21 2021"},
        ]},
    }
    p = ground_profile(_profile(**model), AJAY_TEXT)
    assert p.basic_details.alternate_phone_number == "8768114913"  # the second number of the two
    # the registered number decides which one is the alternate
    p2 = ground_profile(_profile(**model), AJAY_TEXT, primary_phone="8768114913")
    assert p2.basic_details.alternate_phone_number == "+91 9123838162"
    a = p.basic_details.primary_address
    assert (a.country, a.state, a.city, a.street_area_locality) == ("India", "West Bengal", "Purulia", "vill-Hensla, Karmadih")
    exp = p.education_and_experience.experience
    assert [(e.company_name, e.designation, e.from_date) for e in exp][1] == ("Chetu India Pvt Ltd", None, "June 29 2021")
    # the page footer ("Ajay Kuiry 1") and the next employer never become key outcomes
    assert "GLA University" not in (exp[1].key_outcomes or "") + (exp[1].description or "")


def test_scrambled_layout_slips_are_repaired():
    text = "\n".join([
        "## Tobiah Marsden",
        "email: x@example.com · +1 555-o141 Dusseldorf, Germany",
        "## EXPERIENCE",
        "Software Test Engineer Wexford Quality May 2024 - Foundry Present Manchester, England",
        "| Quality Assurance Engineer — Hollerbach | Dec 2024 - | • TypeScript | Quality Labs | Present |",
        "| Cloud Platform Engineer \\ Halberstadt | | Dec 2023 - Jan |",
        "|---|--|---|",
        "| Datawerk | | 2025 |",
        "| Cologne, Germany |",
        "## LANGUAGES",
        "English",
    ])
    model = {
        "basic_details": {"first_name": "Tobia", "last_name": "Marsden", "alternate_phone_number": "+1 555-o141 Dusseldorf, Germany"},
        "education_and_experience": {
            "experience": [
                {"company_name": "Foundry", "designation": "Software Test Engineer", "from_date": "May 2024"},
                {"company_name": "Quality Assurance (QA) Engineer", "designation": "Quality Assurance Engineer", "from_date": "Dec 2024"},
                {"company_name": "Cologne, Germany", "designation": "Cloud Platform Engineer", "from_date": "Dec 2023"},
            ],
            "languages": [{"language": "English"}, {"language": "German"}],  # "German" is only in "Germany"
        },
    }
    p = ground_profile(_profile(**model), text)
    assert p.basic_details.first_name == "Tobiah"  # cut short by the model
    assert p.basic_details.alternate_phone_number == "+1 555-0141"
    # newest first: Dec 2024, May 2024, Dec 2023
    assert [e.company_name for e in p.education_and_experience.experience] == [
        "Hollerbach Quality Labs", "Wexford Quality Foundry", "Halberstadt Datawerk",
    ]
    assert [lang.language for lang in p.education_and_experience.languages] == ["English"]


def test_one_company_split_over_two_jobs_and_a_job_written_twice():
    text = "\n".join([
        "## EXPERIENCE",
        "| Senior Integration Specialist — Brightford | Sep 2023 - |",
        "| Conduit Systems | Present |",
        "| Integration Engineer — Whitmore Lattice | Nov 2021 - Sep |",
        "| Technologies | 2023 |",
    ])
    split = {"education_and_experience": {"experience": [
        {"company_name": "Brightford", "designation": "Senior Integration Specialist", "from_date": "Sep 2023"},
        {"company_name": "Conduit Systems", "designation": "Integration Engineer", "from_date": "Nov 2021"},
    ]}}
    exp = ground_profile(_profile(**split), text).education_and_experience.experience
    assert [e.company_name for e in exp] == ["Brightford Conduit Systems", "Whitmore Lattice Technologies"]
    twice = {"education_and_experience": {"experience": [
        {"company_name": "Brightford", "designation": "Senior Integration Specialist", "from_date": "Sep 2023"},
        {"company_name": "Brightford Conduit Systems"},
    ]}}
    exp = ground_profile(_profile(**twice), text).education_and_experience.experience
    assert [(e.company_name, e.from_date) for e in exp] == [("Brightford Conduit Systems", "Sep 2023")]


def test_education_entries_cleaned_and_lone_years_read():
    text = "\n".join([
        "## EDUCATION",
        "BSc in Software Engineering Riga College of Software Quality, Riga, Latvia",
        "Wexbridge Polytechnic Institute, Manchester, UK",
        "2015 - 2018",
        "M.Tech, BITS Pilani",
    ])
    model = {"education_and_experience": {"education": [
        {"institute_name": "BSc in Software Engineering"},
        {"institute_name": "Wexbridge Polytechnic Institute, Manchester, UK", "degree": "Diploma"},
        {"institute_name": "Wexbridge Polytechnic Institute", "degree": "Diploma"},  # written twice
        {"institute_name": "Fundamentals"},  # a stray piece of a wrapped line
        {"institute_name": "BITS Pilani", "degree": "M.Tech"},  # no "University" in its name, still real
    ]}}
    edu = ground_profile(_profile(**model), text).education_and_experience.education
    assert [(e.institute_name, e.degree, e.to_date) for e in edu] == [
        ("Riga College of Software Quality", "BSc", None),  # "in Software Engineering" is the field
        ("Wexbridge Polytechnic Institute", "Diploma", "2018"),
        ("BITS Pilani", "M.Tech", None),
    ]


def test_certificate_pieces_are_dropped_but_short_real_ones_stay():
    text = "## EXPERIENCE\nSystems Integration Analyst — Marrowgate | Aug 2018 - Sep 2020\n## CERTIFICATES\nPMP\nCertified Data Quality\nPractitioner"
    model = {"education_and_experience": {
        "experience": [{"company_name": "Marrowgate Bridgeworks", "designation": "Systems Integration Analyst"}],
        "certifications": [{"name": "PMP"}, {"name": "Practitioner"}, {"name": "Professional Marrowgate"},
                           {"name": "Systems Integration Analyst"}, {"name": "Certified Data Quality"}],
    }}
    certs = ground_profile(_profile(**model), text + "\nProfessional Marrowgate").education_and_experience.certifications
    assert [c.name for c in certs] == ["PMP", "Certified Data Quality"]


def test_degree_kept_as_the_resume_writes_it():
    text = "## EDUCATION\nBSc in Software Engineering Riga College of Software Quality, Riga, Latvia\n"
    model = {"education_and_experience": {"education": [
        {"institute_name": "Riga College of Software Quality", "degree": "Bachelor's Degree"},  # the model's wording
        {"institute_name": "Bachelor of Science in Systems Administration Riga College of Network Technology",
         "degree": "Bachelor", "field_of_study": "Systems Administration"},  # degree glued to the school
    ]}}
    edu = ground_profile(_profile(**model), text + "Bachelor of Science in Systems Administration Riga College of Network Technology\n")
    assert [(e.institute_name, e.degree, e.field_of_study) for e in edu.education_and_experience.education] == [
        ("Riga College of Software Quality", "BSc", "Software Engineering"),
        ("Riga College of Network Technology", "Bachelor of Science", "Systems Administration"),
    ]


def test_real_upload_slips_dates_order_address_and_names():
    text = "M NIMISHA\n(+91) 75750 31029\n## EXPERIENCE\nNTT Data Feb 2023 - Dec 2025\n## EDUCATION\nBCA, Vadodara, Gujarat\n"
    model = {
        "basic_details": {"first_name": "M NIMISHA", "last_name": "NIMISHA", "alternate_phone_number": "+917575031029",
                          "primary_address": {"city": "248001", "state": "Delhi", "country": "India"}},
        "education_and_experience": {
            "experience": [
                {"company_name": "BlueBlocks", "designation": "Developer", "from_date": "Jan 2024", "to_date": "Dec 2024"},
                {"company_name": "Accenture", "designation": "Team Lead", "from_date": "Jul'24"},
                {"company_name": "NTT Data", "designation": "Engineer", "from_date": "Feb 2023", "to_date": "Dec 2025"},
                {"company_name": "NTT Data", "designation": "Engineer", "from_date": "Apr 2023", "to_date": "Dec 2023"},
            ],
            "education": [
                {"institute_name": "Vadodara, Gujarat", "degree": "BCA"},
                {"institute_name": "BlueBlocks", "degree": "MCA"},  # an employer, not a school
            ],
        },
    }
    p = ground_profile(_profile(**model), text)
    b = p.basic_details
    assert (b.first_name, b.last_name) == ("M", "NIMISHA")
    assert b.alternate_phone_number == "(+91) 75750 31029"
    assert b.primary_address.city is None  # a PIN code is not a city
    exp = p.education_and_experience.experience
    assert [(e.company_name, e.from_date) for e in exp] == [
        ("Accenture", "Jul 2024"), ("NTT Data", "Feb 2023"), ("BlueBlocks", "Jan 2024"),
    ]  # ongoing first, then by end date; the NTT Data project inside the job is dropped
    assert [(e.institute_name, e.degree) for e in p.education_and_experience.education] == [(None, "BCA")]


def test_written_end_date_replaces_a_present_the_model_made_up():
    text = "\n".join([
        "## EXPERIENCE",
        "Database Administrator — Thornfield Data Crafts",
        "Jan 2023 - Jan 2026",
        "QA Tester — Pinegrove Testing | Jan 2021 - Present",
        "## CERTIFICATES",
        "Certified Tester Jan 2021 - Jan 2024",
    ])
    model = {"education_and_experience": {"experience": [
        {"company_name": "Thornfield Data Crafts", "designation": "Database Administrator", "from_date": "Jan 2023", "to_date": "Present"},
        {"company_name": "Pinegrove Testing", "designation": "QA Tester", "from_date": "Jan 2021", "to_date": "Present"},
    ]}}
    jobs = ground_profile(_profile(**model), text).education_and_experience.experience
    assert [(j.company_name, j.to_date, j.currently_working_here) for j in jobs] == [
        ("Pinegrove Testing", None, True),  # really ongoing; the certificate's range is not its own
        ("Thornfield Data Crafts", "Jan 2026", False),
    ]


# A 3-column capability table read one cell per line (an executive resume with no "Skills" heading).
CAPABILITY_TEXT = """EXECUTIVE CAPABILITY MATRIX

Functional Expertise Strategic & Technical Domains Technologies & Tools Governed
\u2022 Program Management (PMO)
\u2022 Operational Excellence
\u2022 Shared Services / Captive Setup
\u2022 Vendor Management & SLA/KPI
Redesign
\u2022 SAP S/4HANA, SAP R/3, Oracle GFS
\u2022 Siebel CRM, Ariba
\u2022 Target Operating Model (TOM)
\u2022 Pre-Sales, Farming & GTM Strategy
\u2022 Entity-Level Strategic Roadmaps
\u2022 ISO Compliance (9001, ISMT, BCP)
\u2022 Cost Rationalization & Chargebacks
\u2022 RPA Platforms, Custom Financial APIs

PROFESSIONAL EXPERIENCE
"""


def test_capability_table_skills_are_cleaned_and_topped_up():
    p = ground_profile(
        _profile(education_and_experience={
            "skills": ["Program Management", "Operational Excellence", "Shared Services / Captive Setup",
                       "Vendor Management & SLA/KPI", "Redesign", "SAP S/4HANA", "Oracle GFS",
                       "Siebel CRM Ariba Target Operating Model Pre-S\u552e"],  # a run-on ending in a stray letter
            "tools": ["SAP S/4HANA", "Oracle GFS", "Siebel CRM", "Ariba", "Target Operating Model (TOM)"],
        }),
        CAPABILITY_TEXT,
    )
    ee = p.education_and_experience
    # the wrapped bullet is rejoined; software also under tools and the run-on are dropped ...
    assert [s.name for s in ee.skills.primary] == [
        "Program Management", "Operational Excellence", "Shared Services / Captive Setup",
        "Vendor Management & SLA/KPI Redesign", "Pre-Sales"]
    # ... and with only 4 left, the free slots are filled from the table, in its order: no "(PMO)" repeat,
    # no software ("SAP R/3"), and a bulleted row is never a label for the next one (else "Target
    # Operating Model" would send "Pre-Sales" to tools, as a label like "Operating systems" would)
    assert [s.name for s in ee.skills.secondary] == [
        "Farming & GTM Strategy", "Entity-Level Strategic Roadmaps", "Cost Rationalization & Chargebacks",
        "RPA Platforms", "Custom Financial APIs"]
    assert ee.tools == ["SAP S/4HANA", "Oracle GFS", "Siebel CRM", "Ariba", "Target Operating Model (TOM)"]


def test_run_on_and_foreign_letter_items_are_dropped():
    text = "SKILLS\nPython, Django, PostgreSQL, Docker, Kubernetes, Linux\nAWS Lambda serverless event driven data pipelines\n"
    p = ground_profile(_profile(education_and_experience={"skills": [
        "Python", "Python Django PostgreSQL Docker Kubernetes Linux", "Django\u00e9",
        "AWS Lambda serverless event driven data pipelines"]}), text)
    names = [s.name for s in p.education_and_experience.skills.primary]
    # a list written as one item, and a letter the resume never uses, are gone; a long item the
    # resume writes as one phrase stays
    assert names[:2] == ["Python", "AWS Lambda serverless event driven data pipelines"]
    assert not any("Kubernetes Linux" in n or "\u00e9" in n for n in names)


# A two-column resume read column by column: "Month'Year" dates on their own line, a side
# column's skills between the jobs, headings split inside their words ("EXPERI E N CE"), and a
# third, older job that autofill does not keep.
APOSTROPHE_DATES_TEXT = """PRIYA DAS
EXPERI E N CE

Northwind Card Services
April'2024 - Feb'2025
Business Analyst

Vendor: Talentbridge Staffing Pvt Ltd.

Corporate card sales, Lead generation, Cold calling, Team handling, New client
acquisition, Achieving monthly targets.
Eastern Fuels Corporation Ltd.
Nov'2020 - Mar'2024
Forecourt Sales Assistant

Customer Relationship Management

Vendor: Talentbridge Staffing Pvt Ltd.

Fleet customer visits, Organizing campaigns, B2B Sales, Handling the lubricants
channel business, Maintaining the customer database for effective relationship
management.
2ndLeaf Online Pvt Ltd.
Dec'2017 - June'2020
Business Development Manager

Bringing sales and generation of revenue, Establishing new accounts, Cold calling.
EDUCATIO N

Hooghly Institute of Management
2017

Master of Business Administration
"""


def test_apostrophe_dates_end_each_role_at_the_next_one():
    from datetime import date

    model = {"education_and_experience": {
        "experience": [
            {"company_name": "Eastern Fuels Corporation Ltd.", "designation": "Forecourt Sales Assistant",
             "from_date": "Nov'2020", "to_date": "Mar'2024"},
            {"company_name": "Northwind Card Services", "designation": "Business Analyst",
             "from_date": "April'2024", "to_date": "Feb'2025"},
        ],
        "education": [{"institute_name": "Hooghly Institute of Management",
                       "degree": "Master of Business Administration", "to_date": "Present"}],
    }}
    p = ground_profile(_profile(**model), APOSTROPHE_DATES_TEXT)
    jobs = p.education_and_experience.experience
    assert [(j.company_name, j.from_date, j.to_date) for j in jobs] == [
        ("Northwind Card Services", "April 2024", "Feb 2025"),
        ("Eastern Fuels Corporation Ltd.", "Nov 2020", "Mar 2024"),
    ]
    fuels = jobs[1]
    # the date line is not description, and the older job (its name, dates, title) is not this one's
    assert "Nov" not in (fuels.description or "") and "2ndLeaf" not in (fuels.description or "")
    assert "Bringing sales" not in (fuels.description or "") + (fuels.key_outcomes or "")
    assert "Vendor: Talentbridge Staffing Pvt Ltd." in fuels.description
    # total experience runs from the older job's start (Dec 2017), read from the split heading's section
    today = date.today()
    assert p.job_profile.total_experience_years == round((today.year * 12 + today.month - 1 - (2017 * 12 + 11) + 1) / 12, 1)
    # "Present" for a degree the resume dates 2017
    edu = p.education_and_experience.education[0]
    assert (edu.to_date, edu.currently_studying_here) == ("2017", False)


def test_a_degree_the_resume_says_is_ongoing_stays_ongoing():
    text = "EDUCATION\nDrexel University, Philadelphia\nAnticipated Graduation: June 20XX\nB.S. Finance\n"
    model = {"education_and_experience": {"education": [
        {"institute_name": "Drexel University", "degree": "B.S. Finance", "to_date": "Present"}]}}
    edu = ground_profile(_profile(**model), text).education_and_experience.education[0]
    assert edu.currently_studying_here


def test_a_grade_is_not_a_school():
    text = "EDUCATION\nTechno Valley Institute\n2015\nBachelor of Business Administration\nDGPA - 7.28\n"
    model = {"education_and_experience": {"education": [
        {"institute_name": "DGPA - 7.28", "degree": "Bachelor of Business Administration", "to_date": "Present"},
        {"institute_name": "Techno Valley Institute", "degree": "Higher Secondary", "to_date": "2015"},
    ]}}
    edu = ground_profile(_profile(**model), text).education_and_experience.education
    assert [(e.institute_name, e.currently_studying_here) for e in edu] == [
        (None, False), ("Techno Valley Institute", False)]


# Dates at the end of each title line, the company first named in the summary, the place in
# brackets after the company, and a third, older job right after the second.
TITLE_DATES_TEXT = """MEERA NAIR
EXECUTIVE OVERVIEW
Built a networking platform (Kestrel Labs) before returning to corporate leadership.

PROFESSIONAL EXPERIENCE

KESTREL LABS (Pune, India)
Founder & Business Lead | Jun 2023 – till date
• Product Execution: Conceptualized and built a business networking platform for small companies.
• MVP Delivery: Led product architecture and go-to-market execution from scratch across regions.

Harbourline Pharma (Bengaluru, India)
Head of Transformation | Dec 2022 – May 2023
• Enterprise Strategy: Formulated the company's growth roadmap and a shared business setup model.
• Centre of Excellence: Built a central CoE for business excellence and project management.
GLOBAL RETAIL CLIENT (Bengaluru, India)
Management Executive (Contractual) | Jun 2022 – Dec 2022
• Operating Models: Performed operational due diligence across captive and outsourced setups.
"""


def test_title_line_dates_end_each_role_and_the_place_is_read():
    model = {"education_and_experience": {"experience": [
        {"company_name": "KESTREL LABS", "designation": "Founder & Business Lead", "from_date": "Jun 2023", "to_date": "Present"},
        {"company_name": "Harbourline Pharma", "designation": "Head of Transformation", "from_date": "Dec 2022", "to_date": "May 2023"},
    ]}}
    jobs = ground_profile(_profile(**model), TITLE_DATES_TEXT).education_and_experience.experience
    kestrel, harbour = jobs
    # read from the entry, not from the summary that names the company first
    assert "networking platform" in (kestrel.description or "") + (kestrel.key_outcomes or "")
    text = (harbour.description or "") + (harbour.key_outcomes or "")
    assert "Enterprise Strategy" in text and "Centre of Excellence" in text
    # the title/date line is not description, and the next (older) entry is not this one's
    assert "Dec 2022" not in text and "GLOBAL RETAIL" not in text and "Operating Models" not in text
    assert (kestrel.location, harbour.location) == ("Pune, India", "Bengaluru, India")


def test_project_links_are_not_extra_social_links_and_education_dates_are_read():
    text = "\n".join([
        "RIYA SEN",
        "https://github.com/riya-sen | https://linkedin.com/in/riya-sen | https://github.com/riya-sen/voice-app",
        "https://github.com/riya-sen/bank-app",
        "EDUCATION",
        "Northfield College of Engineering, B.Tech, Expected 2028",
        "Lakeview Senior Secondary School, Class XII (2024), 72.4%",
    ])
    model = {
        "networking": {"social_links": [
            {"platform": "GitHub", "url": "https://github.com/riya-sen"},
            {"platform": "LinkedIn", "url": "https://linkedin.com/in/riya-sen"},
            {"platform": "GitHub", "url": "https://github.com/riya-sen/voice-app"},
            {"platform": "GitHub", "url": "https://github.com/riya-sen/bank-app"},
        ]},
        "education_and_experience": {"education": [
            {"institute_name": "Northfield College of Engineering", "degree": "B.Tech", "to_date": "Expected 2028"},
            {"institute_name": "Lakeview Senior Secondary School", "degree": "Class XII (2024)", "to_date": "72.4%"},
        ]},
    }
    p = ground_profile(_profile(**model), text)
    assert [l.url for l in p.networking.social_links] == ["https://github.com/riya-sen", "https://linkedin.com/in/riya-sen"]
    btech, school = p.education_and_experience.education
    assert (btech.to_date, btech.currently_studying_here) == ("2028", True)
    assert (school.degree, school.to_date, school.description) == ("Class XII", "2024", "72.4%")


# Plain bullets without marks or full stops, a place written as the first job's company, a
# "Project Name :" field, and the side column's heading between a job's header and its bullets.
PLAIN_BULLETS_TEXT = """KIRAN DAS
Work Experience
Brightline Telematics - Front End Developer
2021 - current Alpharetta, GA
Developed responsive web interfaces using Angular and Bootstrap, resulting in an 18% increase in
mobile users
Migrated web applications from WebLogic to Apache, reducing server maintenance costs by 14%,
amounting to an annual savings of $6.8K
Northgate Cable - Web Developer
2018 - 2021 Sandy Springs, GA
Automated project build processes with Apache Maven, decreasing downtime by 32% during system
updates or additions
Conducted comprehensive software testing using JUnit, which resulted in a 41% reduction in
software bug issues post-release
Merged development branches with Git, avoiding code conflicts and ensuring seamless code
integration in most cases
Improved the website load time by optimizing PostCSS utilities to minify and purge unused
CSS
Mailbox Labs - Junior Web Developer
2016 - 2018 Atlanta, GA
Built email templates
"""


def test_plain_bullets_are_split_and_the_next_job_is_not_read():
    model = {"education_and_experience": {"experience": [
        {"company_name": "Brightline Telematics", "designation": "Front End Developer", "from_date": "2021", "to_date": "Present"},
        {"company_name": "Northgate Cable", "designation": "Web Developer", "from_date": "2018", "to_date": "2021"},
    ]}}
    jobs = ground_profile(_profile(**model), PLAIN_BULLETS_TEXT).education_and_experience.experience
    first, second = jobs
    for job in jobs:
        text = (job.description or "") + (job.key_outcomes or "")
        assert text, job.company_name  # was empty: one run-on paragraph too long to keep
        assert "Alpharetta" not in text and "Sandy Springs" not in text  # the date/place line is the header
    second_text = (second.description or "") + "\n" + (second.key_outcomes or "")
    assert "Conducted comprehensive software testing" in second_text
    assert "Mailbox Labs" not in second_text and "email templates" not in second_text


def test_a_job_read_past_a_project_field_and_the_side_column():
    text = "\n".join([
        "WORK EXPERIENCE",
        "Associate Consultant, Corewell Systems April 2021 to Aug 2023",
        "Project Name : E-Gov",
        "Domain : ERP",
        "E-Governance is an ERP suite that streamlines state level schemes and tenders for many offices.",
        "Sr. Developer Vantage ERP Pvt Ltd.",
        "07/2023 - Present, Noida, Uttar Pradesh",
        "Project",
        "",
        "SKILLS",
        "",
        "* Developed and enhanced ERP modules including CRM, Sales Order and Inventory using ASP.NET.",
        "EDUCATION",
        "B.Tech, Rajpur Engineering College",
    ])
    model = {"education_and_experience": {"experience": [
        {"company_name": "Vantage ERP Pvt Ltd.", "designation": "Sr. Developer", "from_date": "07/2023", "to_date": "Present"},
        {"company_name": "Corewell Systems", "designation": "Associate Consultant", "from_date": "April 2021", "to_date": "Aug 2023"},
    ]}}
    vantage, corewell = ground_profile(_profile(**model), text).education_and_experience.experience
    assert "Developed and enhanced ERP modules" in (vantage.description or "") + (vantage.key_outcomes or "")
    assert "E-Governance is an ERP suite" in (corewell.description or "") + (corewell.key_outcomes or "")


# A student's resume as the bulk run met them: a "Company – Programme" line with the title below,
# numeric dates after the bullets, a training whose place line ("virtual") became a company,
# filler values, a grade as a degree, and the affiliating university as a row of its own.
STUDENT_TEXT = """MEERA PATIL
EDUCATION
Ridgeview Institute of Engineering, Northstate University
B.Tech in Computer Science | CGPA: 7.5
Jul 2024 – Jun 2028
EXPERIENCE
AI & ML INTERN, BRIGHTWAVE TECH SOLUTIONS PVT.LTD
•Worked on machine learning models and data preprocessing.
05/2025 – 06/2025
Pune
Database Solutions certificate, Corewise
07/2025 – 10/2025
virtual
TRAINING & INTERNSHIP
Pickl.AI – TransOrg Analytics.
Summer Intern | 6 Weeks — Certificate
Jul 2025 – Aug 2025
"""


def test_student_resume_slips_found_in_the_bulk_run():
    model = {"education_and_experience": {
        "experience": [
            {"company_name": "BRIGHTWAVE TECH SOLUTIONS PVT.LTD", "designation": "AI & ML INTERN", "from_date": "05/2025", "to_date": "Present"},
            {"company_name": "virtual", "designation": "Database Solutions", "from_date": "07/2025", "to_date": "10/2025"},
            {"company_name": "Pickl.AI", "designation": "TransOrg Analytics", "from_date": "Jul 2025", "to_date": "Aug 2025"},
        ],
        "education": [
            {"institute_name": "Ridgeview Institute of Engineering", "degree": "B.Tech", "field_of_study": "Computer Science", "to_date": "2028"},
            {"institute_name": "Northstate University", "degree": "CGPA: 7.5", "field_of_study": None},
            {"institute_name": "Ridgeview Institute of Engineering", "degree": "None specified", "field_of_study": "None specified", "to_date": "2028"},
        ],
    }}
    ee = ground_profile(_profile(**model), STUDENT_TEXT).education_and_experience
    jobs = {(j.company_name, j.designation): (j.to_date, j.currently_working_here) for j in ee.experience}
    # "05/2025 – 06/2025" ends the job the model called current
    assert jobs[("BRIGHTWAVE TECH SOLUTIONS PVT.LTD", "AI & ML INTERN")] == ("06/2025", False)
    # "virtual" was the training's place line, not an employer
    assert not any(c == "virtual" for c, _ in jobs)
    # the company line is the company; the title is on the line below
    assert ("Pickl.AI – TransOrg Analytics", "Summer Intern") in jobs
    # one school row: no grade as a degree, no filler, no row for the affiliating university
    assert [(e.institute_name, e.degree, e.to_date, e.currently_studying_here) for e in ee.education] == [
        ("Ridgeview Institute of Engineering", "B.Tech", "2028", True),  # a passing year to come: still studying
    ]


def test_a_title_in_another_language_on_the_company_line_is_left_alone():
    text = "KINH NGHIỆM\nCông ty TNHH Vính Tiến Long | Thực tập Sinh\n09.2023 - 12.2023\nHỗ trợ phòng kế toán."
    model = {"education_and_experience": {"experience": [
        {"company_name": "Công ty TNHH Vính Tiến Long", "designation": "Thực tập Sinh", "from_date": "09.2023", "to_date": "12.2023"}]}}
    job = ground_profile(_profile(**model), text).education_and_experience.experience[0]
    assert (job.company_name, job.designation) == ("Công ty TNHH Vính Tiến Long", "Thực tập Sinh")


def test_the_institute_hosting_a_role_does_not_end_its_text():
    # A training or internship at the job seeker's own college: the institute is on the line under the
    # role's title, and also in their education. It is the role's place, not the education section.
    text = """EXPERIENCE
Machine Learning Training (Northgate Skills) June 2026 – Present
Riverside Institute of Technology Lakeview, Delhi
• Working with Python, NumPy and Pandas through hands-on exercises.
• Learning feature engineering and model evaluation on real datasets.
Backend Intern June 2025 - July 2025
Ardent Systems New Delhi
• Built API endpoints and handled database interactions.
EDUCATION
B.Tech, Riverside Institute of Technology 2023 – 2027
"""
    model = {"education_and_experience": {
        "experience": [
            {"company_name": "Machine Learning Training (Northgate Skills)", "designation": "Training Program"},
            {"company_name": "Ardent Systems", "designation": "Backend Intern"},
        ],
        "education": [{"institute_name": "Riverside Institute of Technology", "degree": "B.Tech"}],
    }}
    exp = ground_profile(_profile(**model), text).education_and_experience.experience
    assert exp[0].description == (
        "Working with Python, NumPy and Pandas through hands-on exercises.\n"
        "Learning feature engineering and model evaluation on real datasets."
    )
    assert exp[1].description == "Built API endpoints and handled database interactions."


def test_short_bullets_that_lost_their_marks_are_not_taken_for_the_next_header():
    # The next role (one autofill left out) has its title and dates on one line, so there is no
    # separate company line before it to drop: the role's last short points are sentences.
    text = """EXPERIENCE
Virtual Intern – Cloud Basics (SkillBridge) July 2024 – September 2024
Explored foundational cloud computing concepts.
Studied practical applications of AI and ML.

Virtual Intern – Network Security (SkillBridge) September 2023 - November 2023
Learned basic threats and security best practices.
ACHIEVEMENTS
Best Project Award 2024
"""
    model = {"education_and_experience": {"experience": [{"company_name": "Cloud Basics", "designation": "Virtual Intern"}]}}
    exp = ground_profile(_profile(**model), text).education_and_experience.experience
    assert exp[0].description == "Explored foundational cloud computing concepts.\nStudied practical applications of AI and ML."
