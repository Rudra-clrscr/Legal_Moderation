# Resume autofill: API guide

A user uploads a resume, and BONC Astra AI fills in their BONC profile from it. Admins control which fields are filled, what they are called and which tab they appear in, without a code change.

This guide covers every endpoint of the feature:
- the **profile page**: one extract endpoint (JSON or streamed, with optional SQL save) and the form layout;
- the **admin panel** (new): load, save, preview and reset the field layout;
- the **SQL gateway** (new): the target database schemas the profile can be written to, and a sandbox to test them.

| | |
|---|---|
| **Base URL** | `https://boncaistageapi.boncnetwork.com/svm` |
| **Sign-in** | Every call needs `Authorization: Bearer <AuthToken>` from a BONC **Admin** or **SuperAdmin** account (see [Sign-in](api/README.md#sign-in)) |
| **Accepted files** | PDF, Word (`.doc`, `.docx`), or a photo or scan (PNG, JPEG, TIFF, WEBP, BMP). Max 10 MB |
| **Speed** | About 1.5 minutes per resume. When streaming, the first fields appear after about 10 seconds |
| **Storage** | The resume is deleted as soon as it has been read. The profile is only written to a database when you ask (see [SQL save](#sql-save-and-sandbox)) |
| **Try it** | Swagger: `/svm/docs`, sections **BONC Profile**, **Admin: Autofill fields** and **Admin: SQL Gateway & Sandbox** |

---

## Contents

1. [The endpoints](#1-the-endpoints)
2. [Profile page flow](#2-profile-page-flow)
3. [The result: tabs and fields](#3-the-result-tabs-and-fields)
4. [Profile endpoints](#4-profile-endpoints)
5. [Admin endpoints (new)](#5-admin-endpoints-new)
6. [Admin how-tos](#6-admin-how-tos)
7. [SQL gateway endpoints (new)](#7-sql-gateway-endpoints-new)
8. [What autofill fills](#8-what-autofill-fills)
9. [Errors](#9-errors)

---

## 1. The endpoints

| Method | Path | Called by | Purpose |
|---|---|---|---|
| POST | `/api/profile/extract-resume` | Profile page, backend | Resume → profile. Streams with `stream=true`; one JSON response otherwise. Loads the model itself if needed, and can save to SQL |
| GET | `/api/profile/fields` | Profile page | **New.** The tabs and fields to draw, in order |
| GET | `/api/admin/profile-fields` | Admin panel | **New.** Load the full field layout, including fields that are off |
| PUT | `/api/admin/profile-fields` | Admin panel | **New.** Save the field layout |
| POST | `/api/admin/profile-fields/prompt-preview` | Admin panel | **New.** See what the model will be told, without saving |
| POST | `/api/admin/profile-fields/reset` | Admin panel | **New.** Go back to the built-in layout |
| GET | `/api/admin/sql-schemas` | Admin panel | **New.** List the target SQL schemas and whether a database is configured |
| POST | `/api/admin/sql-schemas/import` | Admin panel | **New.** Add a schema from SQL DDL, a SQL Server column CSV, or JSON |
| POST | `/api/admin/sql-schemas/{schema_id}/activate` | Admin panel | **New.** Mark a schema as active |
| DELETE | `/api/admin/sql-schemas/{schema_id}` | Admin panel | **New.** Delete an imported schema |
| POST | `/api/admin/sql-schemas/preview` | Admin panel | **New.** Show the rows and SQL for a profile, or write them to the sandbox |

`POST /api/profile/warmup` and `POST /api/profile/extract-resume/stream` no longer exist. The extract endpoint warms the model up itself, and streams when asked.

---

## 2. Profile page flow

1. When the profile page opens, call `GET /api/profile/fields` and draw the form from it. Cache it, and fetch it again when `version` changes.
2. When the user picks a resume, call `POST /api/profile/extract-resume?stream=true`. No warm-up call is needed: the server loads the model at startup, and the stream sends a `warming` stage if it was still cold.
3. Fill the form from each `partial` event, then from the final `result` event.
4. The user reviews the fields and saves the profile through the normal BONC profile API. To have this service write the profile straight to the BONC database instead, see [SQL save](#sql-save-and-sandbox).

Because the result follows the same layout as `GET /api/profile/fields`, a form drawn from it keeps working when an admin renames, moves, turns off or adds fields.

---

## 3. The result: tabs and fields

The extract endpoint can return the result in two shapes, chosen with the `layout` query parameter:

| `layout` | Shape | Use it when |
|---|---|---|
| `configured` (default) | Grouped by the admin's tabs and keys, with custom fields. Matches `GET /api/profile/fields` | Drawing the form from the layout |
| `canonical` | The fixed `BONCProfileExtraction` object (sections `basic_details`, `networking`, `education_and_experience`, `job_profile`, `career_preferences`), without custom fields | Code written against the fixed shape. It never changes when an admin edits the layout |

### Default layout

Until an admin changes something, `configured` uses the tabs of the BONC profile page:

| Tab ID (key in the result) | Shown as | Holds |
|---|---|---|
| `basic_details` | Basic Details | Name, alternate phone, gender, primary address, additional addresses |
| `networking` | Networking | Profession, location, date of birth, tag line, about, social links, Profile Visibility (`visibility`) |
| `work_details` | Work & Details | Resume, experience, education, skills, Roles & focus, Availability, key outcomes, languages, certifications, Visibility |
| `career_preferences` | Career Preferences | Mode, job category, employment type, experience and salary range, preferences |

`profile_image` is always at the top level of the result.

**Work & Details keys**, in display order:

| Section on the page | Keys |
|---|---|
| Resume | `resume_file_name` |
| Experience | `experience` (list) |
| Education | `education` (list) |
| Primary / Secondary skills | `skills.primary`, `skills.secondary` (lists of `{name, proficiency, years}`) |
| Roles & focus | `target_roles`, `tools`, `preferred_locations`, `sub_domains`, `industry_clusters`, `work_modes` |
| Availability | `country`, `state`, `city`, `open_to_relocation`, `join_immediately`, `serving_notice_period`, `notice_period_value`, `notice_period_unit`, `is_fresher`, `current_salary_amount`, `current_salary_unit`, `expected_salary_amount`, `expected_salary_unit` |
| Key outcomes | `key_outcomes` (list of lines) |
| Languages | `languages` (list of `{language, proficiency}`) |
| Certifications | `certifications` (list) |
| Visibility | `open_to_work`, `show_job_profile_on_public_profile`, `let_signed_in_members_open_resume`, `share_resume_with_verified_businesses` |
| Not on the page, worked out for you | `total_experience_years`, `current_company`, `current_designation` (from Experience), `linkedin_url` (from Networking) |

### Example (default layout, shortened)

```json
{
  "basic_details": {
    "first_name": "Aarav", "middle_name": null, "last_name": "Mehta",
    "alternate_phone_number": "+91 98765 43210", "gender": null,
    "primary_address": { "house_flat_building": null, "street_area_locality": null, "landmark": null,
                         "country": "India", "state": null, "city": "Gurgaon", "pincode": null },
    "additional_addresses": []
  },
  "networking": {
    "profession": "Senior Software Engineer", "location": "Gurgaon, India", "date_of_birth": null,
    "tag_line": null, "about": "Backend engineer with 6 years building Python APIs and payment systems.",
    "social_links": [{ "platform": "LinkedIn", "url": "https://linkedin.com/in/aarav-mehta" }],
    "visibility": { "about": true, "location": true, "profession": true, "social_links": true, "education": true,
                    "experience": true, "contact_number": false, "email": false, "date_of_birth": false }
  },
  "work_details": {
    "resume_file_name": null,
    "experience": [{
      "company_name": "Nimbus Commerce", "designation": "Senior Software Engineer", "employment_type": "Full-time",
      "location": "Gurgaon", "from_date": "Apr 2021", "to_date": null, "currently_working_here": true,
      "description": "Led payments and invoicing microservices.", "key_outcomes": null
    }],
    "education": [{
      "institute_name": "Delhi Technological University", "degree": "B.Tech", "field_of_study": "Computer Engineering",
      "location": null, "from_date": "2013", "to_date": "May 2017", "currently_studying_here": false, "description": null
    }],
    "skills": { "primary": [{ "name": "Python", "proficiency": null, "years": null }], "secondary": [] },
    "target_roles": [], "tools": ["PostgreSQL", "Docker"], "preferred_locations": [], "sub_domains": ["Payments"],
    "industry_clusters": ["Technology & Software"], "work_modes": [],
    "country": "India", "state": null, "city": "Gurgaon", "open_to_relocation": false,
    "join_immediately": false, "serving_notice_period": false, "notice_period_value": null, "notice_period_unit": null,
    "is_fresher": false, "current_salary_amount": null, "current_salary_unit": null,
    "expected_salary_amount": null, "expected_salary_unit": null,
    "key_outcomes": [], "languages": [], "certifications": [],
    "open_to_work": false, "show_job_profile_on_public_profile": false,
    "let_signed_in_members_open_resume": false, "share_resume_with_verified_businesses": false,
    "total_experience_years": null, "current_company": "Nimbus Commerce",
    "current_designation": "Senior Software Engineer", "linkedin_url": "https://linkedin.com/in/aarav-mehta"
  },
  "career_preferences": {
    "mode": null, "job_category": null, "employment_type": null, "work_mode": null,
    "preferred_country": null, "preferred_state": null, "preferred_city": null,
    "experience_years_min": null, "experience_years_max": null,
    "salary_inr_per_year_min": null, "salary_inr_per_year_max": null,
    "target_roles": [], "work_modes": [], "preferred_locations": [], "open_to_relocation": false
  },
  "profile_image": "data:image/jpeg;base64,/9j/4AAQSkZJRg..."
}
```

Every value is optional. Anything the resume doesn't state is `null`, `false` or `[]`. Custom fields added by an admin appear under their tab with their key, e.g. `work_details.notice_period`.

**Reading a value from the layout:** go to `result[tab.id]`, then follow the field's `key`. A dot in the key means nesting: key `primary_address.city` in tab `basic_details` is at `result.basic_details.primary_address.city`.

### Field types

| `type` | Value in the result | Draw as |
|---|---|---|
| `text` | string or `null` | Text box |
| `date` | string as written on the resume (e.g. `Jul 2021`), or `null` | Text or date box |
| `number` | number or `null` | Number box |
| `boolean` | `true` / `false` (custom fields: also `null`) | Checkbox or switch |
| `select` | one of `options`, or `null` | Dropdown |
| `multiselect` | list of `options` | Multi-select or chips |
| `list` | list of strings | Tags |
| `group_list` | list of objects with the keys in `subfields` | Repeating group (e.g. experience entries) |

---

## 4. Profile endpoints

### POST `/api/profile/extract-resume`: resume to profile

Reads the resume and returns the profile. It loads the model first if it isn't loaded yet. It can stream the profile while the model writes it, and it can write the result to the BONC database.

**Request:** `multipart/form-data`

| Field | Required | Description |
|---|---|---|
| `file` | yes | The resume |
| `primary_phone_number` | no | The user's registered phone number. If the resume shows the same number, it isn't repeated as the alternate number |
| `stream` | no | `true` to stream events (also as the query `?stream=true`, or the header `Accept: text/event-stream`) |
| `user_id` | no | The user's BONC `UserRowId` (UUID). Needed to save to SQL |
| `save` | no | `true` to write the profile to the database in `LEGAL_PROFILE_DB_URL`. Left out: saves when `user_id` is sent and a database is configured |
| `sandbox` | no | `true` to write to the local test database instead (see [SQL save](#sql-save-and-sandbox)) |
| `schema_id` | no | The SQL schema to map onto. Default: the active schema (`bonc_mssql` until an admin changes it) |

**Query:**
- `layout=configured` (default) or `layout=canonical` (see [section 3](#3-the-result-tabs-and-fields));
- `stream=true` (see above);
- `include_sql_preview=true` to add the SQL rows and statements under `_sql`, without writing anything.

Problems with the file, its type or the SQL options come back as normal HTTP errors before any work starts.

#### Streamed (`stream=true`): use it from the profile page

**Response:** `200`, `text/event-stream`.

| Event | Data | What to do |
|---|---|---|
| `stage` | `{"stage": "warming"}` (only when the model was cold), `"reading"`, `"extracting"`, then `"saving"` (only when saving) | Show "Starting up…", "Reading resume…", "Filling in your profile…", "Saving…" |
| `partial` | The profile so far, without `profile_image` (sent many times) | Fill the form from it |
| `result` | The final profile, with `profile_image` (and `_sql` when saving or previewing) | Done: replace the form values with it |
| `error` | `{"code": "...", "message": "...", "status": 422}` | Failed. `status` is what the JSON call would have returned. Ends the stream |

```bash
curl -N -X POST "$BASE/api/profile/extract-resume?stream=true" -H "Authorization: Bearer $TOKEN" \
  -F "file=@resume.pdf" -F "primary_phone_number=+91 98765 43210"
```

The browser's `EventSource` only supports GET, so read the stream with `fetch`:

```js
async function autofillFromResume(file, token, onPartial) {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`${BASE}/api/profile/extract-resume?stream=true`, {
    method: "POST", headers: { Authorization: `Bearer ${token}` }, body: form,
  });
  if (!res.ok) throw (await res.json()).error;          // 401, 413, 415, 422 before the stream starts
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i); buf = buf.slice(i + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1];
      const data = JSON.parse(/^data: (.*)$/m.exec(block)?.[1] ?? "null");
      if (event === "partial") onPartial(data);
      else if (event === "result") return data;
      else if (event === "error") throw data;
    }
  }
}
```

#### One response (no `stream`): use it server to server

Returns the finished profile in one JSON response, e.g. for a .NET job. Set the HTTP timeout to at least 3 minutes; the first call after a restart also waits for the model to load.

**Response:** `200` with the profile (see [section 3](#3-the-result-tabs-and-fields)), plus `_sql` when saving or previewing.

```bash
curl -X POST "$BASE/api/profile/extract-resume?layout=canonical" -H "Authorization: Bearer $TOKEN" \
  -F "file=@resume.pdf"
```

#### SQL save and sandbox

The profile can be written straight to the BONC SQL Server database, mapped onto its tables by a [SQL schema](#7-sql-gateway-endpoints-new). The built-in schema `bonc_mssql` covers `BoncUser`, `UserAddresses`, `UserSocialLinks`, `UserEducations`, `UserExperiences`, `CareerPreferences`, `CandidateProfiles`, `CandidateSkills`, `CandidateCertifications` and `CandidateLanguages`.

| You send | What happens |
|---|---|
| Nothing extra | Nothing is written |
| `user_id` and a database is configured | Written to the database for that user |
| `save=true` | Written to the database. Needs `user_id` (`422 USER_ID_REQUIRED` without it). Fails with `503 DB_NOT_CONFIGURED` when `LEGAL_PROFILE_DB_URL` isn't set |
| `sandbox=true` | Written to a local SQLite test database on the server (`data/sandbox_profile.db`), never to production |
| `?include_sql_preview=true` | Nothing is written; the rows and SQL that would run are returned |

The database is set on the server with `LEGAL_PROFILE_DB_URL` (`mssql://user:password@host:1433/Database` or `sqlite:///path/to/file.db`); see `deploy/.env.example`.

When SQL is involved, the result has an `_sql` object:

```json
"_sql": {
  "schema_id": "bonc_mssql", "schema_name": "BONC Network Staging & Prod (MSSQL)", "dialect": "mssql",
  "target": "database", "saved": true, "user_id": "11111111-2222-3333-4444-555555555555",
  "tables": [
    { "table": "dbo.BoncUser", "operation": "upsert_user", "rows_affected": 1, "rows": [ … ] },
    { "table": "dbo.UserExperiences", "operation": "replace_children", "rows_affected": 2, "rows": [ … ] }
  ],
  "statements": [
    { "table": "dbo.BoncUser", "operation": "upsert_user",
      "sql": "UPDATE \"BoncUser\" SET \"FirstName\" = ?, \"LastName\" = ? WHERE \"UserRowId\" = ?;", "params": [ … ] },
    { "table": "dbo.UserExperiences", "operation": "soft_delete_previous", "sql": "UPDATE \"UserExperiences\" SET \"IsDeleted\" = 1 …", "params": [ … ] },
    { "table": "dbo.UserExperiences", "operation": "insert", "sql": "INSERT INTO \"UserExperiences\" …", "params": [ … ] }
  ],
  "unmapped_profile_fields": [ "profile_image (BoncUser.ProfilePicture expects a stored file URL/path, not raw base64)", "…" ],
  "warnings": [ "3 extracted profile section(s) have no column in `bonc_mssql` and are returned in JSON only." ],
  "queried_back": {}
}
```

The user's own row (`upsert_user`) is updated. List tables (`replace_children`) have the user's earlier rows soft-deleted and the new ones inserted. The profile photo isn't written: the database expects a stored file's URL.

| Property | Meaning |
|---|---|
| `target` | `database`, `sandbox_sqlite` or `preview_only` |
| `saved` | `true` when rows were written |
| `tables` | Per table: the operation, rows affected and the rows |
| `statements` | The SQL with its parameters (values are never put into the SQL text) |
| `unmapped_profile_fields` | Profile fields the schema has no column for |
| `queried_back` | Sandbox only: the rows read back after writing |

```bash
# Save for a user
curl -X POST "$BASE/api/profile/extract-resume" -H "Authorization: Bearer $TOKEN" \
  -F "file=@resume.pdf" -F "user_id=11111111-2222-3333-4444-555555555555" -F "save=true"

# Try it in the sandbox, streamed
curl -N -X POST "$BASE/api/profile/extract-resume?stream=true" -H "Authorization: Bearer $TOKEN" \
  -F "file=@resume.pdf" -F "sandbox=true"
```

---

### GET `/api/profile/fields`: form layout (new)

The tabs and fields the result contains, in display order, as set by the admin. Draw the profile form from it.

- Only fields that are on are listed.
- Tabs with no fields that are on are left out.

**Response:** `200`

```json
{
  "version": 3,
  "tabs": [
    {
      "id": "work_details",
      "label": "Work & Details",
      "fields": [
        { "id": "job_profile.resume_file_name", "key": "resume_file_name", "label": "Resume",
          "type": "text", "options": [], "subfields": [], "builtin": true },
        { "id": "education_and_experience.skills.primary", "key": "skills.primary", "label": "Primary skills",
          "type": "group_list", "options": [], "builtin": true,
          "subfields": [ { "name": "name", "type": "text", "options": [] },
                         { "name": "proficiency", "type": "number", "options": [] },
                         { "name": "years", "type": "number", "options": [] } ] },
        { "id": "custom.notice_period", "key": "notice_period", "label": "Notice period",
          "type": "text", "options": [], "subfields": [], "builtin": false }
      ]
    }
  ]
}
```

| Property | Meaning |
|---|---|
| `version` | Increases every time an admin saves. Refetch the layout when it changes |
| `tabs[].id` | The tab's key in the result |
| `tabs[].label` | The tab name to show |
| `fields[].id` | Stable ID; never changes, even when the field is renamed or moved |
| `fields[].key` | Where the value is inside its tab (dots nest) |
| `fields[].label` | The label to show |
| `fields[].type`, `options`, `subfields` | How to draw it (see [Field types](#field-types)) |
| `fields[].builtin` | `false` for fields an admin added |

---

## 5. Admin endpoints (new)

The admin panel edits the **field layout**. It's one object holding every tab and every field, in display order. Changes apply to the next resume uploaded.

What an admin can change:
- **Tabs:** add, rename, reorder and delete (only when empty).
- **Fields:** rename (label and key), move to another tab, reorder, turn off, give the model an instruction.
- **New fields:** add fields that the model fills from the resume.

### The field layout object

```json
{
  "version": 3,
  "updated_at": "2026-12-01T10:15:00Z",
  "updated_by": "7f3c…",
  "tabs": [
    { "id": "basic_details", "label": "Basic Details" },
    { "id": "networking", "label": "Networking" },
    { "id": "work_details", "label": "Work & Details" },
    { "id": "career_preferences", "label": "Career Preferences" }
  ],
  "fields": [
    { "id": "basic_details.first_name", "key": "first_name", "label": "First Name", "tab": "basic_details",
      "enabled": true, "hint": null, "builtin": true, "type": "text", "options": [], "subfields": [],
      "model_filled": true, "check_in_resume": true },
    "…"
  ]
}
```

**Tab properties**

| Property | Editable | Rules |
|---|---|---|
| `id` | Yes | The tab's key in the result. Lowercase letters, digits and `_`, starting with a letter, max 40 characters. Unique |
| `label` | Yes | The tab name users see. Max 60 characters |

Up to 20 tabs. The order of `tabs` is the display order.

**Field properties**

| Property | Editable | Meaning |
|---|---|---|
| `id` | No | Stable ID. Built-in: the fixed path (`basic_details.first_name`). Custom: `custom.<name>` |
| `key` | Yes | Key in the result, inside its tab. Lowercase letters, digits and `_`; dots nest (max 4 parts). Unique within the tab |
| `label` | Yes | Label shown to users. Max 100 characters |
| `tab` | Yes | The `id` of the tab it appears in |
| `enabled` | Yes | `false` = left out of the result and of `GET /api/profile/fields` |
| `hint` | Yes | Instruction for the model about this field. Max 500 characters. Only used when `model_filled` is `true` |
| `type`, `options` | Custom fields only | See [Field types](#field-types). Custom fields can be `text`, `number`, `date`, `boolean`, `select`, `multiselect` or `list` |
| `check_in_resume` | Custom fields only | Keep a value only if it appears in the resume text. Stops invented values. Default `true` for text, date, number and list |
| `builtin`, `subfields`, `model_filled` | No | Read-only. `model_filled: false` means code works the value out from other fields, so it takes no instruction |

Some fields are switched off in the built-in layout: the Job Profile copies of skills, tools, sub-domains, industry clusters, languages and certifications. Their keys start with `job_profile.`. The Work & Details versions of those lists are the ones shown.

---

### GET `/api/admin/profile-fields`: load the layout

Returns the full layout, including fields that are off. Call it when the admin panel opens.

- **Response:** `200` with the [field layout object](#the-field-layout-object).

```bash
curl "$BASE/api/admin/profile-fields" -H "Authorization: Bearer $TOKEN"
```

---

### PUT `/api/admin/profile-fields`: save the layout

Send the whole layout back, changed. In the body:
- **`version`:** send the version you loaded.
- **Add a field:** include it with an `id` starting with `custom.`, plus `type`, `key`, `label` and `tab`.
- **Remove a custom field:** leave it out.
- **Built-in fields** can't be removed. Turn them off instead; a built-in field that's left out comes back with its defaults.
- **Read-only properties** of built-in fields are ignored.

**Request:** `application/json`

```json
{ "version": 3, "tabs": [ … ], "fields": [ … ] }
```

**Response:** `200` with the saved layout. Its `version` has gone up by 1, and `updated_by` is the admin who saved.

**Errors:**
- `409 FIELD_CONFIG_CONFLICT`: someone saved after you loaded. Nothing was saved. Reload, apply your changes again, and save.
- `422 INVALID_FIELD_CONFIG`: the layout has problems. `error.details.problems` lists every one; show them to the admin. For example:
  - two fields with the same key in one tab;
  - `salary` next to `salary.min` in the same tab;
  - a field in a tab that doesn't exist;
  - a dropdown with no options;
  - a bad tab ID;
  - an unknown field ID;
  - more than 30 custom fields.

```bash
curl -X PUT "$BASE/api/admin/profile-fields" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d @layout.json
```

---

### POST `/api/admin/profile-fields/prompt-preview`: preview the prompt

Shows what the model will be told with the layout being edited. Nothing is saved.

- **Request:** the same body as PUT. `version` is ignored.
- **Response:** `200`

```json
{
  "system": "You are BONC Astra AI. …",
  "user": "… the prompt, with the admin's instructions and custom fields … <resume_text>…",
  "output_schema": { "type": "object", "properties": { … } }
}
```

- **Errors:** `422 INVALID_FIELD_CONFIG`, as for PUT.

---

### POST `/api/admin/profile-fields/reset`: back to built-in

Puts back the built-in layout: the profile page's tabs, keys, labels and on/off settings. Every custom field, instruction, rename and move is removed.

- **Request:** no body.
- **Response:** `200` with the built-in layout. Its `version` keeps increasing, so other admins' open copies get a 409 on save.

```bash
curl -X POST "$BASE/api/admin/profile-fields/reset" -H "Authorization: Bearer $TOKEN"
```

---

## 6. Admin how-tos

Each change is made the same way:
1. `GET /api/admin/profile-fields`;
2. change the object;
3. `PUT` it back.

The snippets show only the part that changes.

**Add a tab.** Append to `tabs`. It shows up once a field is on in it.

```json
"tabs": [ …, { "id": "preferences", "label": "Preferences" } ]
```

**Rename a tab.** Change its `label`. Changing its `id` changes its key in the result; then also change `tab` on every field in it.

```json
{ "id": "work_details", "label": "Work & Resume" }
```

**Reorder tabs or fields.** Change the order of `tabs` or `fields`.

**Rename a field.** Change `label` (what users see) and, if needed, `key` (where it is in the result).

```json
{ "id": "basic_details.first_name", "key": "given_name", "label": "Given name", "tab": "basic_details", … }
```

**Move a field to another tab.** Change its `tab`.

```json
{ "id": "basic_details.alternate_phone_number", "tab": "networking", … }
```

**Turn a field off.** Set `enabled: false`. The model still reads the resume the same way, so fields worked out from it stay correct.

**Tell the model what to look for.** Set `hint` on a field with `model_filled: true`.

```json
{ "id": "education_and_experience.skills.primary", "hint": "Prefer technical skills over soft skills.", … }
```

**Add a new field.** Append to `fields`. The model fills it from the resume.

```json
{ "id": "custom.notice_period", "key": "notice_period", "label": "Notice period", "tab": "work_details",
  "type": "text", "hint": "The notice period as written, like '30 days' or 'Immediate'.", "check_in_resume": true }
```

A dropdown needs `options`:

```json
{ "id": "custom.seniority", "key": "seniority", "label": "Seniority", "tab": "work_details",
  "type": "select", "options": ["Junior", "Mid", "Senior", "Lead"] }
```

**Good to know**
- Each custom field and instruction adds a little time to every resume. The limit is 30 custom fields.
- Instructions and custom fields are added to the model's prompt. With none, the prompt is exactly the built-in, tested one.
- Use `prompt-preview` before saving a big change.
- The demo page (`https://boncaistageapi.boncnetwork.com/svm/profile.html?tab=admin`, or `http://localhost:8080/profile.html?tab=admin` locally) has an **Admin** tab built on these endpoints. It has a Tabs panel, field editing, a prompt preview and a **Test with a resume** button. Its **SQL Sandbox** tab is built on the [SQL gateway endpoints](#7-sql-gateway-endpoints-new).

---

## 7. SQL gateway endpoints (new)

A **SQL schema** says how the profile maps onto database tables: which table each section goes to, and which profile field fills each column. The extract endpoint uses it to [save the profile](#sql-save-and-sandbox). The built-in `bonc_mssql` schema matches BONC's SQL Server database and can't be changed or deleted. Admins can import others.

### The schema object

```json
{
  "id": "bonc_mssql", "name": "BONC Network Staging & Prod (MSSQL)", "dialect": "mssql",
  "description": "…", "source_format": "preset",
  "tables": [{
    "schema_name": "dbo", "table_name": "UserExperiences", "mode": "replace_children",
    "primary_key": "Id", "user_fk_column": "UserId",
    "collection_source": "education_and_experience.experience",
    "soft_delete_column": "IsDeleted", "replace_strategy": "soft_delete",
    "columns": [
      { "name": "Id", "data_type": "uniqueidentifier", "nullable": false, "is_primary_key": true, "source": "$uuid" },
      { "name": "UserId", "data_type": "uniqueidentifier", "nullable": false, "fk_table": "BoncUser", "source": "$user_id" },
      { "name": "CompanyName", "data_type": "nvarchar", "max_chars": 200, "nullable": false, "source": "company_name", "default_value": "" }
    ]
  }],
  "unmapped_profile_fields": [ "…" ], "unmapped_columns": [], "updated_at": null, "updated_by": null
}
```

| Property | Meaning |
|---|---|
| `source_format` | `preset` (built in), `ddl`, `csv` or `json` |
| `tables[].mode` | `upsert_user`: one row per user, updated. `replace_children`: a list (e.g. experience), replaced on each save |
| `tables[].collection_source` | For lists: the canonical profile path the rows come from |
| `tables[].replace_strategy` | How earlier rows are replaced: `soft_delete` (sets `soft_delete_column`) or `delete` |
| `columns[].source` | What fills the column: a canonical profile path, `custom.<id>` for a custom field, or `$user_id`, `$uuid`, `$now`, `$index` |
| `unmapped_profile_fields` | Profile fields with no column in this schema |
| `unmapped_columns` | Columns no profile field fills |

---

### GET `/api/admin/sql-schemas`: list schemas

**Response:** `200`

```json
{ "active_schema_id": "bonc_mssql", "db_configured": false, "schemas": [ { "id": "bonc_mssql", … } ] }
```

`db_configured` says whether `LEGAL_PROFILE_DB_URL` is set, i.e. whether `save=true` can work.

---

### POST `/api/admin/sql-schemas/import`: add a schema

Reads a schema, maps its columns to profile fields by name, and makes it the [active schema](#post-apiadminsql-schemasschema_idactivate-mark-a-schema-active).

**Request:** `application/json`

| Field | Required | Description |
|---|---|---|
| `name` | yes | Display name. Max 120 characters |
| `content` | yes | The schema text. Max 500,000 characters |
| `format` | no | `ddl` (default): `CREATE TABLE` statements. `csv`: a SQL Server `sys.columns` export. `json`: a [schema object](#the-schema-object) |
| `id` | no | Schema ID. Made from `name` when left out. Can't be `bonc_mssql`. An imported schema with the same ID is replaced |
| `dialect` | no | `mssql` (default) |
| `sync_custom_fields` | no | `true` to add each column no profile field fills as a [custom autofill field](#6-admin-how-tos), so the model fills it |

**Response:** `200`

```json
{ "active_schema_id": "hr_db", "schema": { "id": "hr_db", … }, "added_custom_fields": ["custom.notice_days"] }
```

**Errors:** `422 INVALID_SQL_SCHEMA` (no `CREATE TABLE` found, no columns, a bad identifier, or invalid JSON).

```bash
curl -X POST "$BASE/api/admin/sql-schemas/import" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "HR DB", "format": "ddl", "content": "CREATE TABLE Candidates (Id uniqueidentifier PRIMARY KEY, UserId uniqueidentifier, FirstName nvarchar(100), NoticeDays int)", "sync_custom_fields": true}'
```

---

### POST `/api/admin/sql-schemas/{schema_id}/activate`: mark a schema active

**Response:** `200`, the same as the [list](#get-apiadminsql-schemas-list-schemas).

The active schema is the one the extract endpoint and the preview use when no `schema_id` is sent.

**Errors:** `404 SQL_SCHEMA_NOT_FOUND`.

---

### DELETE `/api/admin/sql-schemas/{schema_id}`: delete a schema

Deletes an imported schema. If it was active, `bonc_mssql` becomes active.

**Response:** `200`, the same as the [list](#get-apiadminsql-schemas-list-schemas).

**Errors:** `400 CANNOT_DELETE_PRESET` (for `bonc_mssql`), `404 SQL_SCHEMA_NOT_FOUND`.

---

### POST `/api/admin/sql-schemas/preview`: preview or test in the sandbox

Maps a profile you send onto a schema, without reading a resume. Use it to check a schema before saving real profiles.

**Request:** `application/json`

| Field | Required | Description |
|---|---|---|
| `profile` | yes | A profile in the **canonical** shape (e.g. from `extract-resume?layout=canonical`) |
| `custom` | no | Custom field values, as `{"custom.<id>": value}` |
| `schema_id` | no | Default: the active schema |
| `user_id` | no | Default: `00000000-0000-0000-0000-000000000001` |
| `execute_sandbox` | no | `true` to write the rows to the sandbox database and read them back. `false` (default): only show the SQL |
| `reset_sandbox` | no | `true` to empty the sandbox tables first |

**Response:** `200` with the same object as [`_sql`](#sql-save-and-sandbox). `target` is `preview_only` or `sandbox_sqlite`.

**Errors:** `404 SQL_SCHEMA_NOT_FOUND`.

```bash
curl -X POST "$BASE/api/admin/sql-schemas/preview" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"profile": {"basic_details": {"first_name": "Aarav", "last_name": "Mehta"}}, "execute_sandbox": true}'
```

---

## 8. What autofill fills

| Filled from the resume | Never filled (the user completes them) |
|---|---|
| Name, alternate phone, address | Tag line, about, additional addresses |
| Gender, date of birth (only if written on the resume) | Skill `proficiency` and `years` |
| Profession, location, social links | Certificate expiry date and credential URL |
| Experience (with description and key outcomes from each role's own lines) and education | Salary, and notice period or relocation unless stated |
| Skill names (top 5 primary, up to 6 secondary), tools (up to 20), sub-domains | Profile Visibility and Visibility switches |
| Industry clusters (1–3, from the fixed list, based on the employers) | Career preferences other than work modes |
| Spoken languages, with proficiency only if the resume states a level | Resume file name (the page sets it) |
| Certifications: name, issuer, issue date | |
| Work modes, only from a preferences section of the resume | |
| Profile photo: a face found on the resume | |
| Custom fields added by an admin | |

Values are checked against the resume text before they are returned. Dates are kept as written on the resume (e.g. `2018`, `Jul 2021`). `to_date: null` with `currently_working_here: true` means the role is ongoing ("Present").

Fixed value lists (gender, platforms, employment types, languages, industry clusters, career options) are in [Profile: fixed value lists](api/profile.md#fixed-value-lists).

---

## 9. Errors

The service's errors are JSON, as `{"error": {"code": "...", "message": "...", "details": {...}}}`.

| Status | Code | When |
|---|---|---|
| 400 | `CANNOT_DELETE_PRESET` | Deleting the built-in `bonc_mssql` schema |
| 404 | `SQL_SCHEMA_NOT_FOUND` | No SQL schema with that `schema_id` |
| 409 | `FIELD_CONFIG_CONFLICT` | Saving a layout that someone else changed after you loaded it |
| 413 | `FILE_TOO_LARGE` | The resume is over 10 MB |
| 415 | `UNSUPPORTED_FILE_TYPE` | Not a PDF, Word file or image |
| 422 | `DOCUMENT_UNREADABLE` | The file is empty or can't be read |
| 422 | `PASSWORD_REQUIRED`, `INVALID_PASSWORD` | The PDF is password-protected |
| 422 | `INVALID_FIELD_CONFIG` | The layout has problems; see `details.problems` |
| 422 | `INVALID_SQL_SCHEMA` | An imported SQL schema couldn't be read |
| 422 | `USER_ID_REQUIRED` | `save=true` with no `user_id`. The signed-in admin's ID is never used in its place |
| 500 | `GENERATION_FAILED`, `INTERNAL_ERROR` | The model's answer couldn't be read, or an unexpected failure. Try again |
| 500 | `INVALID_DB_URL`, `UNSUPPORTED_DB_URL`, `DB_DRIVER_MISSING` | The server's `LEGAL_PROFILE_DB_URL` setting is wrong, or `pymssql` isn't installed |
| 502 | `DB_WRITE_FAILED` | The database rejected the write. Nothing is half-written: the write runs in one transaction |
| 503 | `MODEL_UNAVAILABLE` | The model isn't loaded yet (e.g. just after a restart). Retry shortly |
| 503 | `DB_NOT_CONFIGURED` | `save=true` but no database is configured |

Two other error shapes:
- **Sign-in:** `401` (no token, or an invalid or expired one) and `403` (the account isn't an Admin or SuperAdmin) return `{"detail": "..."}`.
- **Request validation:** a missing `file` or a badly formed layout body returns FastAPI's `422` with `{"detail": [ ... ]}`, listing each bad field.

On the streaming endpoint, an error after the stream has started arrives as an `error` event instead of an HTTP status.
