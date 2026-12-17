# Admin: skills memory (field memory)

Resume autofill keeps a memory of the **skills, tools and industries** it knows. After the model answers, every resume's skills, tools and industries are checked against it. All endpoints below need an admin token (see [Sign-in](README.md#sign-in)).

## What it does to each resume

After the model's answer has been checked against the resume text, the memory:

| Step | Example |
|---|---|
| Gives a known name its usual capitals (same name only; another spelling stays as the resume writes it) | `cold calling` → `Cold Calling`; `Excel` stays `Excel` |
| Moves a name to Skills or Tools as the memory lists it, keeping at least 5 skills | `Python` in skills → Tools; `Lead generation` in tools → Skills |
| Removes names an admin **blocked** | `Business Analyst` (a job title) is removed from skills |
| Takes the industry from the employers' names | `American Express Banking Corporation`, `Bharat Petroleum Corporation Ltd.` → *Banking, Financial Services & Insurance*, *Energy & Utilities* |

For the industry: when every employer's name says its industry, those industries replace the model's guess. When one employer's name says nothing (`BONC NETWORK`), the model's choice stays after the named ones.

Autofill still fills only what the resume says. The memory never adds a skill the resume doesn't name.

**Prompt hint (off).** The memory can also list the known names a resume contains in the model's prompt (`LEGAL_FIELD_MEMORY_PROMPT_HINT=true`). With the current model (qwen3.5:2b) this made skills and tools worse: on 20 test resumes, F1 fell from 92.5% to 78.6%, because the model copied names from the list or stopped listing its own. So it is off. Retest it if the model changes.

## Where the names come from

| Source | What | Used |
|---|---|---|
| `seed` | A starting list of about 490 skills and tools in 10 domains (IT, finance, sales and marketing, engineering, healthcare, soft skills, …), with other spellings, plus words in employer names for the 17 industries (`backend/app/services/field_memory_seed.json`) | At once |
| `bonc_taxonomy` | BONC's own lists: `CandidateTaxonomy` rows of type Skill and Tool | At once; BONC decides whether a name is a skill or a tool |
| `user_edit` | What job seekers change on the BONC profile page after autofill | A name users added waits (**pending**) until a 2nd job seeker adds it, or an admin approves it |
| `admin` | Names admins add or change | At once; never overwritten by a sync |

**How it learns from users.** When autofill saves a profile, it records what it saved. The sync compares that with the profile now (`CandidateSkills`, and `Tools` and `IndustryClusters` in `CandidateProfiles`), reading only. It records:
- each name the job seeker **added**;
- each name they **kept** while editing that list;
- each name they **removed**.

The admin list shows the most-removed names first, so wrong names are easy to find and block. An industry the job seeker added is linked to their latest employer (pending, for an admin to approve). Each edit is counted once. With a production database configured (`LEGAL_PROD_PROFILE_DB_URL`), profiles saved through `/api/prod/profile/resume-jobs` are followed in that database the same way: one report per database (`target`: `staging`, `prod`). The production copy on `boncaiprodapi.boncnetwork.com` keeps its own memory, learned from the production database.

The sync runs about a minute after start-up, then every `LEGAL_FIELD_MEMORY_SYNC_MINUTES` (default 360). `POST /api/admin/field-memory/sync` runs it now.

## Endpoints

| Method | Path | What |
|---|---|---|
| GET | `/api/admin/field-memory` | Summary: names by status, kind and source; industry words; job seekers followed; last sync |
| GET | `/api/admin/field-memory/terms` | List names. Filters: `query`, `kind` (`skill`, `tool`), `status` (`active`, `pending`, `blocked`), `source`, `limit`, `offset`. Pending first, then the most-removed |
| POST | `/api/admin/field-memory/terms` | Add a name: `{"name": "Forecourt Operations", "kind": "skill", "aliases": ["Forecourt Ops"]}` |
| PATCH | `/api/admin/field-memory/terms/{term_id}` | Change it: `name`, `kind`, `status` (`active` = approve, `blocked`), `aliases` (replaces them) |
| GET | `/api/admin/field-memory/industry-terms` | Employer words (`keyword`), whole employer names (`employer`) and UN ISIC sections (`isic`, for reference) per industry |
| POST | `/api/admin/field-memory/industry-terms` | Map an employer: `{"industry": "Energy & Utilities", "term": "Indian Oil Corporation", "kind": "employer"}` |
| PATCH | `/api/admin/field-memory/industry-terms/{term_id}` | Move it to another `industry`, or approve or block it (`status`) |
| POST | `/api/admin/field-memory/sync` | Learn from BONC now (read only) |
| POST | `/api/admin/field-memory/preview` | `{"resume_text": "…"}` → the known names in the text, and the prompt hint (`null` while the hint is off) |

Error codes: `TERM_EXISTS` (409, the name or one of its spellings is already known), `ALIAS_TAKEN` (409), `TERM_NOT_FOUND` (404), `UNKNOWN_INDUSTRY` (422, not one of the 17 industry clusters), `FIELD_MEMORY_OFF` (503), `DB_NOT_CONFIGURED` (503, sync without a BONC database).

The local test page (`/profile.html`, **Admin** tab, **Skills memory**) does the same: review waiting names, approve or block, change skill or tool, add a name, and learn from BONC now.

## Settings

| Setting | Default | |
|---|---|---|
| `LEGAL_FIELD_MEMORY_ENABLED` | `true` | Off: autofill works as before, without the memory |
| `LEGAL_FIELD_MEMORY_PROMPT_HINT` | `false` | List the known names in the prompt (see above) |
| `LEGAL_FIELD_MEMORY_SYNC_MINUTES` | `360` | How often to learn from BONC (`0` = only on request) |

The memory is a SQLite file, `field_memory.db`, in the data folder (the `data` volume on the server), so it keeps what it learned across deploys.

## How it maps to the taxonomy design

| Design table | Here |
|---|---|
| `skills_master` (canonical name, Technical / Non-Technical / Domain, domain, status) | `skills_master`, plus `kind` (skill or tool, as BONC's lists split them) and user counts |
| `skill_aliases` | `skill_aliases` |
| `industry_domain_map` | `industry_terms`: employer words and employers → the 17 industry clusters BONC uses. The 21 UN ISIC sections are stored under the cluster each belongs to |
| `candidate_skills` | BONC's own `CandidateSkills` table (autofill already writes it) |
| `skill_relationships` (Next.js implies React) | Not used: autofill fills only skills the resume names |
| Proficiency levels, CEFR, functional domains, country licences | Not used by autofill yet |
