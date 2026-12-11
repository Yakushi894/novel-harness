# novel-harness

[Japanese README](README.md) / Design document: `DESIGN.md` (Japanese)

Prebuilt image (Docker Hub): https://hub.docker.com/r/yuichi894/novel-harness

## Overview

A controller container for novel generation. It lives on a Synology NAS and drives an inference PC (XeStrata / Strata) on your LAN over its OpenAI-compatible API, from per-chapter generation to revision and combined output. **By default everything stays on your local network** and no manuscript text is sent out. OpenAI-compatible external APIs (Z.ai, Sakura AI Engine, or any other compatible API) can optionally be selected in Settings (see "External API providers").

**It runs straight from the Synology Container Manager GUI:** start the image, then enter the server's address in the settings page. No terminal required.

### Workspaces and pipeline

Workspaces are **per story**. Each workspace follows a fixed pipeline:

1. **Load source**: Enter the concept and settings, or upload an existing text file as source material. **Initial document analysis** extracts a foundation brief (premise, characters, plot so far, style, open threads) used in every later step.
2. **Next-chapter content**: Generate all chapter outlines in one pass, then edit and approve them. "Expand chapters" chains a detailed plan per chapter; after body generation the plan syncs to the actual text.
3. **First pass (draft)**: A *prompt-design layer* writes a chapter-specific instruction sheet, and the chapter is written from it. Each chapter is summarized for the next chapter's context (summary chaining).
4. **Second pass (revision)**: Once all chapters exist, the container posts "please switch the model" to Synology Chat, detects the switch via `/v1/models`, and starts the revision automatically (**no timeout**; reminders are sent). With an external provider there is no switch to wait for; the per-provider "revision model" is used instead.
   - The revision is **proofreading**: meaning, content and plot stay; only grammar, typos, unnatural Japanese and stray Chinese/English are fixed (a foreign character's own lines are kept).
   - **Thread mode** (no switching): each chapter runs in its own thread (independent context) from draft to finish.
   - **Single-chapter mode**: an "instructions (TXT attachable) → output" form for one-chapter works.
5. **PHP / TXT output**: A small PHP page (Web Station) concatenates the final chapters for reading and .txt download.

### Features

- **The model follows the remote API**: model names are not pinned; every request uses whatever model the server is serving.
- **UI**: the sidebar lists workspaces and chapters. While a job runs, the work page updates asynchronously with elapsed time and token usage. Generation runs in the container's worker, so it continues after you close the browser; chapter pages stream the body and Think live.
- **Minimum chapter length** (5,000–50,000 characters): drafts are continued until they reach it, otherwise the job errors. Context Window 64k–512k (body and revision use 80% of it as the output cap).
- **Loop and failure detection**: repeating body/Think output stops reception and leaves an incident log. An empty body is never saved as a finished chapter, and chapters interrupted by an error or a stop return to a re-runnable state.
- **Chapter pages and state chain**: outline → body → Think → state → revision notes. Regeneration from revision notes is two-step (review a revised outline, then rebuild the body). Each chapter takes a start state and hands its end state to the next.

### External API providers (OpenAI-compatible: Z.ai, Sakura AI Engine, others)

- Choose either "Local LLM (XeStrata)" or "OpenAI-compatible API". For the latter, pick a service: Z.ai (preset), Sakura AI Engine (preset), or Other (enter a URL).

- **When an external provider is selected, prompts including your settings, sources and manuscript text are sent to that provider.** It takes effect only after you tick that provider's own consent checkbox and save. While active, every page shows an "external transmission: <provider> (<model>)" banner, and notices and Chat notifications name the provider.
- The model list is fetched automatically from the provider's `/models` (when you save an API key, when Settings is opened and the cached list is older than 24 hours, on a connection test, or with "Save and fetch model list"). Fetching is not generation, so it costs nothing and does not use free quota.
- Models are picked from a list. Only models verified as free on the price list are marked "(free)" (Z.ai: GLM-4.7-Flash and GLM-4.5-Flash); paid models show their prices. For Sakura, free use depends on your contract plan (free / pay-as-you-go). On Z.ai and Sakura, fetched models that are not in the built-in catalog are treated as possibly paid.
- **Other OpenAI-compatible APIs** (OpenRouter, OpenAI, a self-hosted vLLM, etc.) are used with a URL (https only), an API key and a model. **There is no free/paid detection and no billing limit (billing guard) for them.** Check pricing and usage limits on the provider's side.
- A connection test is available in Settings (Z.ai: one short message to a free model; Sakura and others: model list).
- The output cap is limited automatically to the model's maximum and context length. Input that doesn't fit fails instead of being truncated.
- Changing a provider's URL clears its saved API key (enter it again).

### Web search and derivative-work mode

- **Term lookup**: looks up a word and saves a "term memo" used in later generation. Choose the dictionaries in Settings: Japanese Wiktionary / Wikipedia / Pixiv Encyclopedia / Niconico Pedia / the web (Pixiv and Niconico are used only as search-result excerpts, with the source noted).
- **Term check (automatic)**: the model flags words in your settings, request and sources that need looking up (slang, abbreviations, real proper nouns, technical terms); missing ones are searched and added to the glossary DB. Character names and invented words are skipped. It runs before outline and draft generation only when that text has changed (per-run limit in Settings, default 5).
- **Glossary DB**: learned meanings **survive workspace deletion** and are reused by other stories.
- **Derivative-work mode**: a per-work ON/OFF. When ON, a character profile (pronouns, speech endings, catchphrases) can be built from public material and used in generation.

Web search sends only the search terms (words and character names), never manuscript text. **Web search starts OFF in a new installation** (turn it on in Settings; existing installations keep their setting).

### Settings page

Editable in the Web UI, applied immediately (no restart):

- Provider (Local: XeStrata URL and API key, empty if your LAN doesn't need one / OpenAI-compatible API: Z.ai / Sakura / other), external consent, models, revision model, connection test
- **Context Window** (live re-allocation of every Max Tokens, red warning above 90%) and a separate revision window, **Max Tokens** per stage, Temperature
- Retry count and wait for connection drops, web search and dictionaries, term-check limit
- Synology Chat webhook URL (like API keys, not shown again after saving)

The UI token is optional on a LAN (no authentication while `UI_TOKEN` is empty). State-changing requests have a CSRF Origin check; behind a proxy, allow extra origins via `UI_ALLOWED_ORIGINS`. With an empty `UI_TOKEN`, other hostnames are rejected as a DNS-rebinding guard; allow MagicDNS or custom domains via `UI_ALLOWED_HOSTS`.

## Usage

### 1. Deploying to Synology DSM (Container Manager)

Identical on a physical DSM and on Virtual DSM. Install **Container Manager** from Package Center first.

#### Option A: GUI only (recommended)

1. In File Station, create `/volume1/docker/novel-harness/data` and `/volume1/docker/novel-harness/works`.
2. In **Container Manager** → "Registry", download `yuichi894/novel-harness` (tag `latest`).
3. Create a container from the image:
   - Port: local `18080` → container `8080`
   - Volumes: `/volume1/docker/novel-harness/data` → `/data`, `/volume1/docker/novel-harness/works` → `/works`
   - Enable the restart policy
4. Run it and open `http://<NAS address>:18080/`.
5. On first run, open **Settings** and enter the inference server URL (e.g. `http://192.168.1.10:8080`).

No environment variables are required (optional initial values for advanced users; see `.env.example`).

#### Option B: Project (compose)

A project with the bundled `docker-compose.yml` gives the same result:

```yaml
services:
  harness:
    image: yuichi894/novel-harness:latest
    container_name: novel-harness
    restart: unless-stopped
    ports:
      - "18080:8080"
    volumes:
      - /volume1/docker/novel-harness/data:/data
      - /volume1/docker/novel-harness/works:/works
```

#### Updating and backups

1. In "Registry", download `yuichi894/novel-harness:latest` again.
2. GUI containers: stop → "Reset" → run. Projects: "Build" → "Run".
3. Your data (works, settings, glossary DB) lives on the volumes (/data and /works), so rebuilding never deletes it.

At the bottom of Settings you can **download / restore a full backup (zip)**. API keys and the webhook URL are not included; a restore keeps your current values, but an API key is kept only if the provider URL is unchanged. Provider selection and external consent stay as they were before the restore. Taking a backup temporarily needs free space about the size of the database.

### 2. Create a work and generate

1. Create a workspace on the top page (title, concept, settings, chapter count; a source TXT can be dragged & dropped).
2. "2. Next-chapter content (chapter outlines)" → edit and save (approve). Optionally "2.5 Expand chapters".
3. "3. First pass" → instruction sheet, body and summary per chapter.
4. "4. Second pass" → when the Chat notification arrives, switch the model on the inference PC (not needed with an external provider).
5. Download the combined text from the PHP page or the work page.

### 3. Deploying the PHP output page

Place `php/index.php` on a Web Station site and set `WORKS_ROOT` at the top to the works folder path. Works with final chapters are listed for reading (serif type, table of contents, vertical/horizontal toggle) and .txt download. Replace this file when the PHP page is updated.

## Layout

- `app/` — the FastAPI application (pipeline, generation, prompt-design layer, settings UI, Chat notifications, model-switch detection, external providers)
- `docker-compose.yml` — production (Docker Hub image) / `docker-compose.dev.yml` — development (builds from source)
- `php/index.php` — combined-output page for Web Station
- State is stored in SQLite (`/data`) and per-work folders (`/works`)

## Notes

- Strata-family servers have **no model-switching API** (only load/unload), so the local revision pass is "notify + manual switch + automatic detection" by design.
- Thinking tokens count toward the output cap.
- The UI is for LAN / Tailscale access only. Do not expose it to the internet.
