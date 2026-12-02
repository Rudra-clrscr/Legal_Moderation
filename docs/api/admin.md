# Admin: autofill fields

An admin controls resume autofill from the frontend, with no code change:
- **add and rename tabs**, and change their order;
- **rename** a field (its label and its key in the result);
- **move** it to another tab, or a new tab;
- **turn it off**;
- give the model an **instruction** for it;
- **add new fields** that the model fills from the resume.

Changes apply to the next resume.

[Back to the overview](README.md) · Base URL `https://boncaistageapi.boncnetwork.com/svm` · All calls need `Authorization: Bearer <AuthToken>` (Admin or SuperAdmin)

| Endpoint | Use for |
|---|---|
| `GET /api/profile/fields` | **Every frontend**: how to draw the autofill form (tabs and fields in order) |
| `GET /api/admin/profile-fields` | Admin screen: load the full layout, including fields that are off |
| `PUT /api/admin/profile-fields` | Admin screen: save the whole layout |
| `POST /api/admin/profile-fields/prompt-preview` | Admin screen: see what the model will be told, before saving |
| `POST /api/admin/profile-fields/reset` | Admin screen: back to the built-in layout |

## How it works

- **The result follows the layout.** `POST /api/profile/extract-resume` (and `/stream`) group the result by the layout's tabs and keys, and include custom fields. A form drawn from `GET /api/profile/fields` therefore keeps working when fields are renamed, moved, turned off or added.
- **The default layout is the BONC profile page.** Until an admin saves, the tabs are Basic Details, Networking, Work & Details and Career Preferences (see [Default layout](profile.md#default-layout-the-profile-page-tabs)). The model's prompt is the same as with no layout at all. Add `?layout=canonical` to an extract call to always get the fixed `BONCProfileExtraction` shape, without custom fields.
- **Rename and move** only change where a value appears. The model reads the resume the same way.
- **Off** leaves the field out of the result. The model still reads the resume, so fields worked out from it stay correct (e.g. the current company from the Experience entries).
- **Instructions** (`hint`) are added to the model's prompt for that field. They only work for fields the model writes (`model_filled: true`). Fields with `model_filled: false` are worked out by code from other fields, so they can't take an instruction.
- **Custom fields** are added to the model's prompt and output. Their values are type-checked. With `check_in_resume` (the default for text, date, number and list fields), a value is kept only if it appears in the resume, which stops invented values.
- **Cost:** each custom field and instruction makes every resume take slightly longer on the CPU. There is a limit of 30 custom fields.

---

## GET `/api/profile/fields` — Form layout

**Use it when** drawing the autofill form. Cache it, and fetch it again when `version` changes.

**Response:** `200`

```json
{
  "version": 3,
  "tabs": [
    {
      "id": "basic_details",
      "label": "Basic Details",
      "fields": [
        {"id": "basic_details.first_name", "key": "given_name", "label": "Given name", "type": "text",
         "options": [], "subfields": [], "builtin": true},
        {"id": "basic_details.gender", "key": "gender", "label": "Gender", "type": "select",
         "options": ["Male", "Female", "Other"], "subfields": [], "builtin": true}
      ]
    },
    {
      "id": "work_details",
      "label": "Work & Details",
      "fields": [
        {"id": "custom.notice_period", "key": "notice_period", "label": "Notice period", "type": "text",
         "options": [], "subfields": [], "builtin": false}
      ]
    }
  ]
}
```

Only fields that are on are listed, in display order. Tabs with no fields that are on are left out.

**Field types**

| `type` | Value in the result | Draw as |
|---|---|---|
| `text` | string or `null` | Text box |
| `date` | string as written on the resume, or `null` | Text or date box |
| `number` | number or `null` | Number box |
| `boolean` | `true` / `false` / `null` | Checkbox or yes/no |
| `select` | one of `options`, or `null` | Dropdown |
| `multiselect` | list of `options` | Multi-select |
| `list` | list of strings | Tags |
| `group_list` | list of objects with the keys in `subfields` | Repeating group (e.g. education entries) |

**Where a value is in the result:** `result[tab.id]`, then follow `key`. A dot means nesting: key `primary_address.city` → `result.basic_details.primary_address.city`. `profile_image` is always at the top level of the result.

---

## GET `/api/admin/profile-fields` — Full layout

**Use it when** opening the admin screen.

**Response:** `200`

```json
{
  "version": 3,
  "updated_at": "2026-11-30T13:46:51Z",
  "updated_by": "7f3c…",
  "tabs": [{"id": "basic_details", "label": "Basic Details"}, "…"],
  "fields": [
    {
      "id": "basic_details.first_name", "key": "given_name", "label": "Given name", "tab": "basic_details",
      "enabled": true, "hint": null, "builtin": true, "type": "text", "options": [], "subfields": [],
      "model_filled": true, "check_in_resume": true
    },
    "…"
  ]
}
```

| Field property | Editable | Meaning |
|---|---|---|
| `id` | No | Stable ID. Built-in: the fixed path (`basic_details.first_name`). Custom: `custom.<name>` |
| `key` | Yes | Key in the result, inside its tab. Lowercase letters, digits and `_`; dots nest (max 4 parts) |
| `label` | Yes | Label shown to users (max 100 characters) |
| `tab` | Yes | The tab's `id` |
| `enabled` | Yes | `false` = left out of the result |
| `hint` | Yes | Instruction for the model (max 500 characters). Ignored when `model_filled` is `false` |
| `type`, `options` | Custom fields only | See [Field types](#get-apiprofilefields--form-layout) |
| `check_in_resume` | Custom fields only | Keep a value only if it appears in the resume |
| `builtin`, `subfields`, `model_filled` | No | Read-only details |

The order of `tabs` and `fields` is the display order. `updated_by` is the admin ID from the BONC token of whoever saved last.

---

## PUT `/api/admin/profile-fields` — Save the layout

Send the whole layout back, changed. In the body:
- **Add a field:** include it with an `id` starting with `custom.`, plus a `type`, a `key` and a `tab`.
- **Remove a custom field:** leave it out.
- **Built-in fields** can't be removed. Turn them off instead; if one is left out it comes back with its defaults.
- **Add a tab:** include it in `tabs`, as `{"id": "preferences", "label": "Preferences"}`. The `id` is the tab's key in the result (lowercase letters, digits and `_`); the `label` is the name users see.
- **Rename a tab:** change its `label`. Changing its `id` changes the key in the result; change the `tab` of its fields to match.
- **Reorder tabs:** the order of `tabs` is the display order.
- **Delete a tab:** leave it out. It must have no fields left in it.
- A tab with no fields that are on is left out of the result and of `GET /api/profile/fields`.

**Request:** `application/json`, `{"version": 3, "tabs": [...], "fields": [...]}`. Read-only properties of built-in fields are ignored.

```json
{"id": "custom.notice_period", "key": "notice_period", "label": "Notice period", "tab": "work_details",
 "type": "text", "hint": "The notice period as written, like '30 days' or 'Immediate'.", "check_in_resume": true}
```

**Response:** `200` with the saved layout, with `version` increased by 1.

**Errors:**
- **`409 FIELD_CONFIG_CONFLICT`:** someone saved after you loaded (your `version` is old). Nothing was saved. Reload, apply your changes again, and save.
- **`422 INVALID_FIELD_CONFIG`:** `error.details.problems` lists every problem, for example:
  - two fields with the same key in one tab;
  - `salary` next to `salary.min`;
  - a tab that doesn't exist;
  - a dropdown with no options;
  - an unknown field ID.

---

## POST `/api/admin/profile-fields/prompt-preview` — Preview the prompt

Send the layout being edited (same body as PUT; `version` is ignored). Nothing is saved.

**Response:** `200`, `{"system": "...", "user": "...", "output_schema": {...}}`. This is the model's instructions, the prompt with the resume's place marked, and the JSON shape the model must write.

**Errors:** `422 INVALID_FIELD_CONFIG`, as for PUT.

---

## POST `/api/admin/profile-fields/reset` — Back to built-in

Back to the built-in layout: the profile page's tabs, keys, labels and on/off settings. Removes every custom field, instruction, rename and move.

**Response:** `200` with the built-in layout (its `version` keeps increasing).

---

## Trying it locally

The local demo page (`http://localhost:8080/profile.html?tab=admin`, not deployed) has an **Admin** tab built on these endpoints. It lets you add, rename and reorder tabs (the **Tabs** panel), edit the fields, preview the prompt, save, and **test with a resume** to see the result exactly as the API returns it.
