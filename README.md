Documentation: https://spmadridlaw.sg.larksuite.com/wiki/P4PjwIk5Qia557kqfRHlYA0Yguf

# Lark Base row processor (prototype)

Tick rows in a Lark Base grid, click a link in Lark, and the backend runs each ticked row through
an LLM and attaches the generated CSV(s) in the grid's `Output CSV for NLU` column (as well as
streaming instant download links in the browser). Gemini is the default provider, using the native
Gemini API with `gemini-4-hydrogen` and medium thinking. Other supported providers are configured
through `LLM=nanogpt`, `LLM=openai`, or `LLM=stub`; see `.env.example` for their settings.

The app keeps nothing on disk or in memory between requests. The grid's `Status` and
`Output CSV for NLU` columns are the only state, so it runs on serverless hosts such as Vercel where
each request may land on a different instance.

## How it works

1. A user ticks **Process Row?** on one or more rows in Lark.
2. The user clicks the link in Lark and signs in with Lark if they are not already (see "Who can open the pages"). It opens a confirmation page listing the ticked rows and checkboxes for the disposition prompt blocks to generate (this page changes nothing). You can also pre-select prompts via deep links like `/run?prompt=rpc_ptp,claiming_paid` (or `?prompt=all`).
3. Clicking **Run** processes the ticked rows inside that request, one at a time, and streams each row to the page as it finishes:
   - the grid is read, and the first ticked row becomes `Status = Queued` with its box unticked, so a second run cannot pick it up again
   - the row's attachments are downloaded from Lark and passed to the LLM with the composed prompt blocks from `backend/prompts/`
   - selecting 1–3 blocks runs a single composed LLM call; selecting 4+ blocks including `rpc_ptp` automatically chains Call 2 (non-RPC dispositions) on top of Call 1's `RPC + PTP` CSV to prevent structural drift and output truncation
   - when `rpc_ptp` is not selected, the row's stored `_RIGHT_PARTY_CONTACT.csv` and `_PTP.csv` outputs are downloaded and used as a locked baseline (one call, original attachments included, `backend/prompts/_attachment_grounding.txt` added). Rows without a usable stored baseline still run with the plain single-call prompt and are labelled "ungrounded" in the run result; the run page warns about them before you click Run
   - the backend maps each generated CSV slice to Phoenix AI 3 rule records and automatically replaces the matching `(rule_name, placement_name)` groups when Phoenix ingestion is configured; a failed ingestion leaves the generated CSV attached and marks the ingestion result without changing `Status = Integrated`
   - the backend deterministically slices Phoenix AI 3 outputs by `Rule Name` so each disposition gets its own CSV (`<date>_<record_id>_<rule_name>.csv`), uploaded and attached in `Output CSV for NLU` (alongside instant **Download** / **Preview / Copy CSV** links on the page, and a **Download All** combined CSV link)
   - the row becomes `Integrated`, or `Failed` if anything went wrong, then the next ticked row starts
4. A run starts no new row once `RUN_BUDGET_SECONDS` (default 150) have passed. Rows it did not reach stay ticked, and the page says how many. Click **Run** again to continue.
5. The **Status of all rows** page (`/status`) lists every processed row with its status and attached CSV(s), read from the grid.

To process a row again, tick its box again. Only the attachment(s) matching the re-run
disposition(s) or filename are replaced in `Output CSV for NLU`; attachments from other
dispositions remain in the cell. If the re-run fails, the previous CSV(s) stay in the row and the
Status says `Failed`.

## The grid

Existing columns: `Data Collection Date` (date), `Sub-campaign (Doc Class 6)` (single select),
`QA Guidelines/PhoneMon (Bank)` (attachment). Add four columns:

| Column | Type | Options |
| --- | --- | --- |
| `Process Row?` | Checkbox | |
| `Status` | Single select | `Not Processed`, `Queued`, `Integrated`, `Failed` |
| `Output CSV for NLU` | Attachment | |
| `NLU Ingestion` | Text | Phoenix ingestion result |

The names are constants at the top of `backend/lark_base.py`.

## Phoenix AI 3 ingestion

Set `PHOENIX_API_BASE_URL` and `PHOENIX_INGEST_API_KEY` in the transcoder environment to enable automatic ingestion. Leave both unset to keep CSV-only operation. Phoenix must expose `POST /api/v3/rules/bulk_replace/` and configure the matching value in `RULE_INGEST_API_KEYS`.

The transcoder accepts both the 14-column CSV schema and the current 15-column schema with `Intent Definition`. It maps the CSV headers to Phoenix's snake_case rule fields, converts numeric values, sets `entity` to `null`, and sends one request per processed grid row. Phoenix atomically replaces only the matching `(rule_name, placement_name)` groups. Other rules and placements remain unchanged. A Phoenix failure does not remove the generated CSV attachments; the `NLU Ingestion` field records the failure for the next normal run.

## One-time Lark setup

1. In the Lark developer console, enable the **`bitable:app`** scope for the app (tenant token scopes)
   and release a version. It also covers uploading the CSV; no other scope was needed.
2. Add the app to the Base itself. This is separate from the scope: the scope lets the app call the
   API, and this step lets it touch this one Base. Open the Base in a browser, click `…` at the top
   right, then **More → Add Document App**, search for the app and give it edit rights. If the Base
   has advanced permissions turned on, give it manage rights. The app only shows up in the search
   once it has a Base or docs scope enabled. Without this step every call fails with
   `403 / 91403 Forbidden`, even with the scope released.
3. Copy `.env.example` to `.env` and fill in `LARK_APP_ID`, `LARK_APP_SECRET`, `BASE_APP_TOKEN`,
   `TABLE_ID`, `GEMINI_API_KEY`, and the sign-in settings from the next section.
4. Install dependencies: `pip install -r requirements-dev.txt`.

Check the setup (prints the row count, any missing columns, and the ticked rows):

```
python -m backend.lark_base list
```

A `403 / 91403 Forbidden` error means step 2 is not finished (see Troubleshooting).

`BASE_APP_TOKEN` can be the token in the Base's URL even when the Base is opened from a wiki page.
For uploads the app looks up the Base's own token from that wiki node, so no extra setting is needed.

## Who can open the pages

The pages are open only to members of one Lark organization. Anyone else who opens a link is sent to
Lark to sign in, and is refused if they are not a member. The Base itself is still read and written
by the app (tenant token), not by the signed-in user; sign-in only decides who may use the pages.

Behind the scenes: `/login` sends the browser to Lark's sign-in page (authorization code with PKCE),
`/oauth/callback` exchanges the code, asks Lark who the user is, and checks that the user's
`tenant_key` is `LARK_TENANT_KEY`. The user's Lark token is used once and not stored. The session is
a signed cookie (HttpOnly, SameSite=Lax, Secure on https) that lasts 8 hours, and the Run button's
form carries a CSRF token. Nothing is stored on the server. The code is in `backend/lark_auth.py`.

Setup:

1. In the developer console, open the app's **Security Settings** and add the redirect URLs, one per
   place you run it: `https://<your-project>.vercel.app/oauth/callback` and
   `http://localhost:8000/oauth/callback`. Each must match `LARK_REDIRECT_URI` exactly. Vercel preview
   URLs differ from the production domain, so sign-in works only on a domain you registered.
2. Set `LARK_REDIRECT_URI` and `SESSION_SECRET` (generate one with
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`), in `.env` and in Vercel.
3. Start the app with `LARK_TENANT_KEY` empty, open `/run` and sign in. The refusal page shows your
   organization's `tenant_key`. Put it in `LARK_TENANT_KEY`, restart (or redeploy), and sign in again.
   While it is empty, nobody gets in.
4. Optional: in the console's **Availability** settings, limit the app to certain people or
   departments. Lark then refuses everyone else before this app is asked.

To end all sessions at once, change `SESSION_SECRET`.

## Run it on your machine

Without the link (command line, attaches CSVs in Lark; pass `--output-dir output` to also save locally):

```
python -m backend.pipeline --list-prompts                    # list available disposition prompt blocks
python -m backend.pipeline --dry-run                         # list what would be processed, change nothing
python -m backend.pipeline --run                             # process ticked rows with default rpc_ptp prompt
python -m backend.pipeline --run --prompt rpc_ptp,claiming_paid
python -m backend.pipeline --run --prompt all                # chained Call 1 (RPC+PTP) -> Call 2 (non-RPC)
```

With the link:

```
uvicorn backend.app:app --port 8000
```

Open `http://localhost:8000/run` and sign in. `backend/app.py` builds the app from `.env` when it is
imported.

### Expose the local app through ngrok

Ngrok is a tunnel to the local process, not a process manager. Keep Uvicorn and ngrok running, and
use a reserved ngrok domain if the Lark link must remain stable:

```
uvicorn backend.app:app --port 8000
ngrok http --domain=<your-reserved-domain> 8000
```

Set the callback to the public HTTPS URL before starting Uvicorn:

```
LARK_REDIRECT_URI=https://<your-ngrok-domain>/oauth/callback
```

Register that exact callback URL in the Lark developer console. A temporary ngrok URL requires a
new `LARK_REDIRECT_URI`, a matching Lark redirect entry, and an application restart whenever it
changes. HTTPS makes the session cookie secure, as required for a public tunnel.

## Deploy to Vercel

1. Create a Vercel project from this folder (Git import, or `vercel deploy`). Vercel finds `backend/app.py`
   and the `app` in it, and installs `requirements.txt`. `requirements-dev.txt`, `tests/` and `.env`
   are left out by `.vercelignore`.
2. In the project's Environment Variables, set `LARK_APP_ID`, `LARK_APP_SECRET`, `BASE_APP_TOKEN`,
   `TABLE_ID`, `LARK_REDIRECT_URI`, `SESSION_SECRET`, `LARK_TENANT_KEY`, `GEMINI_API_KEY`. Optional:
   `RUN_BUDGET_SECONDS`, `LARK_UTC_OFFSET_HOURS`.
3. Use the production domain for the link in Lark: `https://<your-project>.vercel.app/run`.
   Check that it opens in a private window without a Vercel login, and then goes to Lark's sign-in page.
   Vercel's Deployment Protection settings can put a login in front of a deployment.

Time limit: `vercel.json` sets the function's `maxDuration` to 300 seconds, the maximum on the
Hobby plan. `RUN_BUDGET_SECONDS` must stay well below it, because a row that has started is never cut
short by the app. A row takes one Lark download, one (or two chained) LLM call(s) (each waits up to
300 seconds, and a retry if the reply is not a valid CSV), and upload(s) to Lark. If Vercel ends the
request while a row is running, that row stays `Queued`: tick it again. On a plan with a longer
limit, raise `maxDuration` in `vercel.json` and `RUN_BUDGET_SECONDS` together.

Edits to `backend/prompt.txt` or `backend/prompts/` take effect after a redeploy, because the files are part of the deployment.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `403 / 91403 Forbidden` from `python -m backend.lark_base list`, or the link page says "Cannot read the grid" | The app is not a member of the Base. Do setup step 2. Adding the scope alone does not fix it. |
| `python -m backend.lark_base list` reports a missing column | Add it to the grid with the exact name from "The grid", or fix the constant in `backend/lark_base.py`. |
| Row ends `Failed` with `Lark API error 1061044 ... parent node not exist` | The upload target is wrong. For a Base opened from a wiki, the app must be able to read the wiki node to find the Base's own token. Check that the app can open the wiki page the Base sits in. |
| Row ends `Failed` with a provider `429` | Rate limit or quota exceeded. The call was already retried twice. Wait, tick the row again, or switch `LLM`. |
| Row ends `Failed` with `no usable CSV` or `cut off` | The model's reply was not a CSV with a header and consistent columns, or it hit its output limit. Make the prompt more specific, or split the attachment. |
| Row stays `Queued` and unticked | The run was cut off (the host's time limit, or the process stopped) while this row was running. Tick it again. |
| The run page says rows are "still ticked" | The time budget ran out before they were reached, or they could not be claimed. Click Run again. |
| Server exits at startup with `GEMINI_API_KEY is not set` | Add the key to `.env`, or set `LLM=stub` to run without an external provider. |
| Server exits at startup with `Missing environment variables: ... LARK_REDIRECT_URI` or `SESSION_SECRET` | Set them (see "Who can open the pages"). The pages must never be open to everyone. |
| Sign-in ends on a page saying `LARK_TENANT_KEY is not set` | Expected on the first sign-in. Copy the `tenant_key` it shows into `LARK_TENANT_KEY` and restart. |
| Sign-in ends on "only for members of the organization" | The signed-in Lark account belongs to another organization than `LARK_TENANT_KEY`. |
| Lark's sign-in page rejects the `redirect_uri` | The URL in `LARK_REDIRECT_URI` is not in the app's Security Settings redirect list, or differs from it in any character. |
| Sign-in ends with `You do not have access to this app` | The app's Availability settings in the developer console do not include this user. |
| Every sign-in returns to the sign-in page | The browser refuses the cookie: check that the site is opened over https (or localhost) and that cookies are not blocked. |
| `uvicorn` starts but never listens, with an asyncio "is not the running loop" error | Seen once on Python 3.14 on Windows. Start it again. |
| Attachment download returns 403 | A Base with advanced permissions needs the app to have manage rights, and the download call may also need the `extra` parameter. |

## Limits of this prototype

- A run handles as many rows as fit in its time budget; click Run again for the rest.
- Two runs started at the same moment on different server instances can pick the same row. The claim
  step makes this unlikely, not impossible. Two runs in one process are refused.
- The reason a row failed is shown on the page of the run that processed it (and in the host's logs), not in the grid.
- Attachments are sent to the configured LLM provider (Gemini `gemini-4-hydrogen` with medium thinking by default). Use only non-confidential files if required by your data policy.
- A reply that is not a valid CSV, does not match the active rule schema, or contains an
  unrequested disposition fails before anything is uploaded. A reply with a structural CSV error is
  asked for once more; after the second try the row is `Failed`. A reply cut off at the output limit
  also fails the row.
- Prompt templates in `backend/prompts/` (and legacy `backend/prompt.txt`) substitute `{date}` and `{sub_campaign}` with the row's values.
- Supported attachment types: PDF, Word, PowerPoint, Excel and OpenDocument files, TXT, MD, HTML,
  CSV, PNG, JPEG, WebP. Anything else fails the row with `unsupported attachment type`.
- The CSV is uploaded as UTF-8 without a byte order mark, so Excel may show non-ASCII text wrongly when it opens the file directly.

## Tests

```
python -m pytest
```

## Files

| File | Purpose |
| --- | --- |
| `backend/app.py` | Entrypoint: builds the app from the environment. Used by `uvicorn backend.app:app` and by Vercel |
| `backend/web.py` | The link: confirmation page, streamed run with inline CSV downloads, status page, sign-in routes |
| `backend/lark_auth.py` | Sign-in with Lark: authorization code with PKCE, tenant check, signed session cookies |
| `backend/pipeline.py` | Row model, `run_ticked_rows()` / `process_ticked_rows()`, and the command-line entry point |
| `backend/prompts.py`, `backend/prompts/` | Modular disposition prompt registry, prompt composition, and Stage 2 chaining |
| `backend/llm.py` | LLM interface, provider switch (`LLM`), stub, OpenAI-compatible client (`OpenAICompatibleLLM` / `NanoGPTLLM`), and Google Gemini client (`GeminiLLM`) |
| `backend/lark_base.py` | Base client (tenant token, list/update records, attachment download and upload), settings, `.env` loading, column names |
| `vercel.json`, `.vercelignore`, `.python-version`, `requirements.txt` | Vercel deployment settings. `requirements-dev.txt` adds `uvicorn` and `pytest` for local work |
| `lark-prototype-research.md` | Earlier design research (superseded by this README) |
| `backend/prompt.txt` | Legacy single-call prompt reference |

## Rule CSV schema (v1 / v2)

Set `RULE_SCHEMA` in the environment and restart the app to switch schemas. The default is v2, a
15-column CSV that adds `Intent Definition` after `Intent`. Set `RULE_SCHEMA=v1` for the 14-column
layout. Both schemas are accepted for stored RPC + PTP baselines, and the active schema is required
for newly generated output. The disposition blocks are shared.
