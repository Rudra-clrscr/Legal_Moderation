# Profile: resume autofill

Upload a resume and get back the BONC user profile fields filled in from it. The fields cover basic details, networking, education and experience, skills, languages, certifications, career preferences and the profile photo. The user reviews and saves them in the BONC profile form. Nothing is stored on this service: the resume is deleted as soon as it has been read.

[Back to the overview](README.md) · Base URL `https://boncaistageapi.boncnetwork.com/svm` · All calls need `Authorization: Bearer <AuthToken>`

**Typical flow (single endpoint):**
1. Warmup runs automatically on server startup and on-demand if cold — no separate `/warmup` call is required.
2. When the user uploads a resume, call `POST /api/profile/extract-resume` (set `stream=true` or `Accept: text/event-stream` for live SSE progress, or omit for a single JSON response; pass `user_id` / `save=true` to persist directly to the configured SQL database, or `sandbox=true` to test against the isolated SQLite sandbox).
3. In streaming mode, show fields as `partial` events arrive, and replace them with the final `result`.

**Accepted files:** PDF, Word (`.doc`, `.docx`), or a photo or scan (PNG, JPEG, TIFF, WEBP, BMP). Max 10 MB. Scanned and image resumes are read with the Structural Vision Model.

**Speed:** about 1.5 minutes per resume on this server. With streaming enabled, the first fields appear after about 10 seconds.

---

## POST `/api/profile/extract-resume` — Resume to profile (JSON or SSE + optional SQL save)

Single unified endpoint that automatically warms up BONC Astra AI if needed, reads the resume, returns the [profile object](#the-profile-object-boncprofileextraction), and optionally writes mapped rows directly to the target SQL database (or isolated SQLite sandbox).

**Request:** `multipart/form-data`

| Field | Required | Description |
|---|---|---|
| `file` | yes | The resume |
| `primary_phone_number` | no | The user's registered phone number. If the resume shows the same number, it isn't repeated as the alternate number |
| `user_id` | no | BONC `UserRowId` (UUID) for SQL persistence. Required with `save=true`; the signed-in admin's ID is never used instead |
| `save` | no | `true` to write directly to the configured database (`LEGAL_PROFILE_DB_URL`). Defaults to `true` when `user_id` is passed and `LEGAL_PROFILE_DB_URL` is configured |
| `sandbox` | no | `true` to run SQL mapping against the isolated local SQLite sandbox DB (`sandbox_profile.db`) |
| `schema_id` | no | Target SQL schema ID (defaults to active schema, e.g. `bonc_mssql`) |
| `stream` | no | `true` (or query `?stream=true`, or header `Accept: text/event-stream`) to stream SSE events |

**JSON Response:** `200` with a [profile object](#the-profile-object-boncprofileextraction) (plus `_sql` write/preview metadata when `save`, `sandbox`, or `?include_sql_preview=true` is active).

**Streaming Response (`stream=true` or `Accept: text/event-stream`):** `200`, `text/event-stream`. File size, type, and validation problems return standard HTTP errors before the stream starts. SSE events:

| Event | Data | What to do |
|---|---|---|
| `stage` | `{"stage": "warming" | "reading" | "extracting" | "saving"}` | Show live status (`warming` appears only if the model was cold) |
| `partial` | A profile object (without `profile_image`) | The profile so far; sent many times while the model writes. Fill the form from it |
| `result` | The final profile object (with `profile_image`, and `_sql` if SQL save/sandbox/preview is active) | Done. Replace the form values with this |
| `error` | `{"code": "...", "message": "...", "status": 422}` | Failed; `status` is the HTTP status the non-streaming call would have returned. Ends the stream |

**Errors:**
- `413 FILE_TOO_LARGE`
- `415 UNSUPPORTED_FILE_TYPE`
- `422 DOCUMENT_UNREADABLE` / `USER_ID_REQUIRED`
- `502 DB_WRITE_FAILED`
- `503 MODEL_UNAVAILABLE` / `DB_NOT_CONFIGURED`

```bash
# JSON (one response, auto-warmup + save to configured DB)
curl -X POST "$BASE/api/profile/extract-resume" -H "Authorization: Bearer $TOKEN" \
  -F "file=@resume.pdf" -F "primary_phone_number=+91 98765 43210" -F "user_id=11111111-2222-3333-4444-555555555555" -F "save=true"

# SSE stream + SQLite sandbox
curl -N -X POST "$BASE/api/profile/extract-resume?stream=true" -H "Authorization: Bearer $TOKEN" \
  -F "file=@resume.pdf" -F "sandbox=true"
```

---

## The profile object (`BONCProfileExtraction`)

**Two shapes.** The object below is the fixed shape. Add `?layout=canonical` to an extract call to get it.

Without that, the extract endpoints return the result grouped like the BONC profile page (see [Default layout](#default-layout-the-profile-page-tabs)). An admin can change that layout: add and rename tabs, and rename, move, turn off and add fields (see [Admin: autofill fields](admin.md)). Draw the form from `GET /api/profile/fields`.

Every field is optional. A field is filled only if the resume states it; anything else is `null` or an empty list for the user to complete. Some fields are never filled by autofill; see [What autofill fills](#what-autofill-fills).


```json
{
  "basic_details": {
    "first_name": "Priya", "middle_name": null, "last_name": "Sharma",
    "alternate_phone_number": "+91 91234 56789",
    "gender": null,
    "primary_address": {
      "house_flat_building": null, "street_area_locality": "Koramangala", "landmark": null,
      "country": "India", "state": "Karnataka", "city": "Bengaluru", "pincode": "560034"
    },
    "additional_addresses": []
  },
  "networking": {
    "profession": "Senior Backend Engineer",
    "location": "Bengaluru, India",
    "date_of_birth": null,
    "tag_line": null,
    "about": null,
    "social_links": [
      {"platform": "LinkedIn", "url": "https://www.linkedin.com/in/priya-sharma"},
      {"platform": "GitHub", "url": "https://github.com/priyasharma"}
    ],
    "visibility": {
      "about": true, "location": true, "profession": true, "social_links": true, "education": true,
      "experience": true, "contact_number": false, "email": false, "date_of_birth": false
    }
  },
  "education_and_experience": {
    "education": [
      {"institute_name": "NIT Trichy", "degree": "B.Tech", "field_of_study": "Computer Science",
       "location": "Tiruchirappalli", "from_date": "2014", "to_date": "2018",
       "currently_studying_here": false, "description": "CGPA 8.4"}
    ],
    "experience": [
      {"company_name": "Acme Payments", "designation": "Senior Backend Engineer",
       "employment_type": "Full-time", "location": "Bengaluru", "from_date": "Jul 2021", "to_date": null,
       "currently_working_here": true, "description": "Owns the settlement service ...",
       "key_outcomes": "• Cut settlement time from 6 h to 40 min"}
    ],
    "skills": {
      "primary": [{"name": "Python", "proficiency": null, "years": null}, {"name": "Go", "proficiency": null, "years": null}],
      "secondary": [{"name": "Kubernetes", "proficiency": null, "years": null}]
    },
    "tools": ["PostgreSQL", "Kafka", "Docker"],
    "industry_clusters": ["Banking, Financial Services & Insurance"],
    "sub_domains": ["Payments"],
    "languages": [{"language": "English", "proficiency": "Fluent"}, {"language": "Hindi", "proficiency": null}],
    "certifications": [
      {"name": "AWS Certified Developer – Associate", "issuer": "Amazon Web Services",
       "issue_date": "2022", "expiry_date": null, "does_not_expire": false, "credential_url": null}
    ]
  },
  "career_preferences": {
    "mode": null, "job_category": null, "employment_type": null, "work_mode": "Hybrid",
    "preferred_country": null, "preferred_state": null, "preferred_city": null,
    "experience_years_min": null, "experience_years_max": null,
    "salary_inr_per_year_min": null, "salary_inr_per_year_max": null,
    "target_roles": [], "work_modes": ["Hybrid"], "preferred_locations": [], "open_to_relocation": false
  },
  "profile_image": "data:image/jpeg;base64,/9j/4AAQSkZJRg..."
}
```

### Default layout: the profile page tabs

Without `?layout=canonical`, and until an admin changes the layout, the result has these tabs, in this order:

| Tab ID (key in the result) | Shown as | What it holds |
|---|---|---|
| `basic_details` | Basic Details | Same as above |
| `networking` | Networking | Same as above, including `visibility` |
| `work_details` | Work & Details | `education_and_experience` and `job_profile` together, in the page's order: `resume_file_name`, `experience`, `education`, `skills` (`primary`, `secondary`), then Roles & focus (`target_roles`, `tools`, `preferred_locations`, `sub_domains`, `industry_clusters`, `work_modes`), Availability (`country`, `state`, `city`, `open_to_relocation`, `join_immediately`, `serving_notice_period`, `notice_period_value`, `notice_period_unit`, `is_fresher`, salary fields), `key_outcomes`, `languages`, `certifications`, the four Visibility switches, and `total_experience_years`, `current_company`, `current_designation`, `linkedin_url` (worked out from Experience and Networking) |
| `career_preferences` | Career Preferences | Same as above |

`profile_image` stays at the top level. Job Profile keeps copies of the skills, tools, sub-domains, industry clusters, languages and certifications; those copies are off by default, so each value appears once in `work_details`.

### What autofill fills

| Filled from the resume | Never filled (the user completes them) |
|---|---|
| Name, alternate phone, address | `tag_line`, `about`, `additional_addresses` |
| | `networking.visibility` (Profile Visibility switches; always the defaults shown above) |
| `gender`, `date_of_birth` (only if written on the resume) | Skill `proficiency` and `years` |
| Profession, location, social links | Certificate `expiry_date`, `credential_url` |
| Education, experience (with `description` and `key_outcomes` from each role's own lines) | Career preferences other than `work_modes` / `work_mode` |
| Skill names (top 5 primary, up to 6 secondary), tools, sub-domains | |
| Industry clusters (1–3, chosen from the fixed list based on the employers) | |
| Spoken languages, with `proficiency` only if the resume states a level | |
| Certifications: name, issuer, issue date; `does_not_expire` if the resume says so | |
| `work_modes` / `work_mode`, only from a preferences section of the resume | |
| `profile_image`: a face found on the resume | |

Industry clusters are the one judgement call: the model picks the sectors that fit the candidate's employers. Everything else is copied from the resume and checked against its text.

### Field notes

| Field | Notes |
|---|---|
| `from_date`, `to_date`, `issue_date`, … | Text as written on the resume (e.g. `2018`, `Jul 2021`), not normalised to a date format |
| `to_date: null` + `currently_working_here: true` | The role (or study) is ongoing ("Present") |
| `key_outcomes` | Measurable achievements as `• ` bullets, up to 500 characters |
| `skills.*.proficiency`, `skills.*.years` | Always `null` from autofill; the user sets them in the form. Proficiency is 1–10: 1–3 Basic, 4–6 Intermediate, 7–8 Advanced, 9–10 Master |
| `profile_image` | The face found on the resume (face detection on the embedded images or page), as a JPEG data URL ready for `<img src>`; `null` if there is none |

### Fixed value lists

| Field | Allowed values |
|---|---|
| `basic_details.gender` | `Male`, `Female`, `Other` |
| `networking.social_links[].platform` | `LinkedIn`, `Twitter`, `Instagram`, `Facebook`, `GitHub`, `Website`, `Other` |
| `experience[].employment_type` | `Full-time`, `Part-time`, `Contract`, `Internship` |
| `languages[].proficiency` | `Elementary`, `Conversational`, `Professional`, `Fluent`, `Native / Bilingual` |
| `industry_clusters[]` | `Technology & Software`, `Banking, Financial Services & Insurance`, `Healthcare & Pharma`, `Consumer & Retail`, `Logistics & Supply Chain`, `Manufacturing & Industrial`, `Energy & Utilities`, `Telecom & Media`, `Education & EdTech`, `Real Estate & Construction`, `Automotive & Mobility`, `Travel, Hospitality & Food Services`, `Professional Services & Consulting`, `Government & Public Sector`, `Agriculture & Food Processing`, `Non-Profit & Social Impact` |
| `career_preferences.mode` | `Looking for Job`, `Looking for Talent` |
| `career_preferences.job_category` | `Information Technology`, `Sales & Marketing`, `Finance & Accounting`, `Human Resources`, `Operations & Logistics`, `Manufacturing & Production`, `Engineering`, `Healthcare & Medical`, `Education & Training`, `Design & Creative`, `Legal & Compliance`, `Customer Support`, `Business Development`, `Research & Development`, `Supply Chain` |
| `career_preferences.employment_type` | `Full-Time`, `Part-Time`, `Contract`, `Internship`, `Freelance` |
| `career_preferences.work_mode`, `work_modes[]` | `Hybrid`, `Remote`, `On-Site` (`work_mode` is the first of `work_modes`) |

`experience[].employment_type` uses `Full-time` (lowercase t) while `career_preferences.employment_type` uses `Full-Time`. That follows the BONC profile spec; map them as they are.
