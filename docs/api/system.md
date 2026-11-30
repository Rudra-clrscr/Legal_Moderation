# System: health and engine

[Back to the overview](README.md) · Base URL `https://boncaistageapi.boncnetwork.com/svm`

## GET `/api/health` — Health check

**Public:** no token needed. Reports whether the service is up and whether the AI model is loaded.

**Use it for** uptime monitoring, load balancer checks, or to wait until the model is ready after a restart before sending work.

**Response:** `200`

```json
{
  "status": "ok",
  "llm": {
    "state": "ready",
    "error": null,
    "provider": "ollama",
    "model_name": "BONC Astra AI",
    "model_path": "BONC Astra AI"
  },
  "vision_model": "BONC Astra AI - Structural Vision Model (SVM)",
  "parsers_available": ["BONC Astra AI - Structural Vision Model (SVM)", "pypdf"],
  "word_converters": ["libreoffice"]
}
```

| Field | Meaning |
|---|---|
| `status` | `ok` whenever the service answers |
| `llm.state` | BONC Astra AI: `ready`, or `loading` / `not_loaded` / `error` (with `llm.error`). Chat, risk analysis, summaries and resume autofill need `ready` |
| `vision_model` | Name of the document reader for scans and images |
| `parsers_available` | Ways the service can read documents |
| `word_converters` | Present when `.doc` / `.docx` uploads are supported |

```bash
curl "$BASE/api/health"
```

---

## GET `/api/engine` — Current engine setting

Sign-in required. Returns the default engine for generation and the model provider.

**Use it when** you need to know the setting. The app doesn't need this.

**Response:** `200` `{"engine": "auto", "provider": "ollama"}`

---

## POST `/api/engine` — Change the engine setting

Sign-in required. Sets the default `engine` (`auto`, `cpu` or `gpu`) for requests that don't send one.

**Use it when:** don't, on this server. It has no GPU, so `auto` and `cpu` behave the same. This is kept for development machines with a GPU.

**Request:** `application/json` `{"engine": "cpu"}`

**Response:** `200` `{"engine": "cpu", "status": "ok"}`
