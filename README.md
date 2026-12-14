# Vouch — Buyer's Copilot

**Deployed Cloud Run URL:** https://vouch-ai-41122305755.us-east1.run.app (sign in with a Columbia account)

Vouch protects people buying secondhand on marketplaces like Facebook Marketplace, Craigslist and others. It works in two stages:

1. **Before you message:** paste or import a listing. Vouch checks the ad for scam patterns, prices it against new retail (Shopify Shop MCP, with Google Search as a fallback), and writes a **first message that tests the seller** (ask to see it in person, pay after checking it, plus one question only the real owner can answer).
2. **While you talk:** paste each seller reply (or the whole chat, or screenshots) into the chat panel. Vouch re-checks the conversation, highlights the exact sentence that is a red flag, and suggests your next reply.

---

## How it works

![How Vouch works: you paste a listing; it is matched to known scams and checked for scope; four sub-agents (listing auditor, conversation auditor, price agent, investigator agent) check it in parallel; a fact check drops unsupported flags; a judge decides the verdict.](docs/architecture.png)

- **Investigator agent** (`app/investigator.py`, `app/tools.py`): a Gemini function-calling loop that decides what to check about the businesses, websites, and third parties behind a listing (no checks for a private seller with nothing to look up), follows leads (search a name → find its site → check the domain's age → read its contact page), and returns facts with sources. Up to 8 tool calls / 75 s.
- **Scam playbooks** (`app/playbooks/`, `app/playbook.py`): 10 common buying, selling and housing scams, written from FTC, FBI and BBB guidance. Each listing is matched to the ones it resembles, so the auditors know the warning signs and the investigator knows what to check. [SCAM_LANDSCAPE.md](SCAM_LANDSCAPE.md) shows which scams Vouch covers and which are out of scope.
- **Auditors** (`gemini-4-neon`) flag scam behavior in the listing and the seller's messages against a shared category policy (`app/policy.py`), each with an exact quote.
- **Claim checker** (`gemini-4-hydrogen`, low thinking, re-checks unsure claims at high thinking) labels each flag as really present, negated, or only reported.
- **Judge** (`gemini-4-neon`): no fixed verdict rules. It sees the listing, chat, flags, price check, and the investigator's facts as plain observations, decides the verdict, and must cite the facts behind it. Python only removes quotes that aren't really in the text, supplies a fallback verdict if the model returns none, and shows any hard flag as a Caution when the verdict is Looks Legit.
- **Safety:** every URL from a listing or chat is fetched through `app/netguard.py` (public IPs and standard ports only, every redirect re-checked, size/time caps). API keys travel in headers, not URLs.

---

## Concept-to-File Mapping

| Concept (group) | What it does here | Files |
| :--- | :--- | :--- |
| **Structured output** (Tools and Harnesses) | Every agent returns JSON validated into Pydantic models. | [app/schemas.py](app/schemas.py) |
| **Guardrails** (Tools and Harnesses) | Quote verification, seller-only attribution, URL fetch safety, rate limiting. | [app/guardrails.py](app/guardrails.py), [app/netguard.py](app/netguard.py), [app/main.py](app/main.py) |
| **Human-in-the-loop approval** (Tools and Harnesses) | Vouch never messages or pays: you copy the suggested reply, confirm imported chat speakers, and approve checkout in a modal. | [app/static/index.html](app/static/index.html), [app/main.py](app/main.py) |
| **RunContext / State** (Tools and Harnesses) | `ThreadContext` caches listing results and the investigation across chat turns. | [app/schemas.py](app/schemas.py), [app/agents.py](app/agents.py) |
| **Inspecting reasoning tokens** (Reasoning) | Gemini's thought summaries (`includeThoughts`) are streamed while a check runs and shown live, for both Vouch and plain Gemini, and kept under "Show How Vouch Decided" / "Show How Gemini Decided". | [app/llm_client.py](app/llm_client.py), [app/progress.py](app/progress.py), [app/static/index.html](app/static/index.html) |
| **Dynamic reasoning effort** (Reasoning) | The claim checker re-asks only low-confidence claims at high thinking. | [app/verifier.py](app/verifier.py) |
| **An offline eval suite** (Evaluation) | Gold-labeled test sets with deterministic checks, scored against a plain-LLM baseline. | [eval/](eval/) |
| **Parallel fan-out** (Multi-Agent) | Listing auditor, conversation auditor, pricing agent, and investigator run concurrently. | [app/agents.py](app/agents.py) (`analyze_thread`) |
| **Deep research** (Multi-Agent) | The investigator plans its own research on the seller: it decides which checks to run, follows leads across results (search a name → find its site → check how old the domain is → read its pages), and returns facts with sources. Up to 8 tool calls / 75 s. | [app/investigator.py](app/investigator.py), [app/tools.py](app/tools.py) |
| **Generator/Critic pattern** (Multi-Agent) | Auditors propose flags; the claim checker on a separate small model accepts or rejects each one. | [app/verifier.py](app/verifier.py) |
| **Including a third-party MCP Server** (Coding Agents) | Shopify Shop MCP for live retail prices (`search_catalog`, `get_product`) and guest checkout (`create_checkout`). | [app/mcp_client.py](app/mcp_client.py), [app/agents.py](app/agents.py) |
---

## Grader Tasks & Expected Outputs

All three tasks are built into the website as buttons, so there is nothing to type or paste. Open the deployed URL and, under **Check a Listing**, find the **Try a Demo** row with three buttons, one per task below. Clicking a button fills in the listing and the chat with the seller; then click **Check Listing** (about a minute). Vouch answers **Run** (`RUN_BUY_NEW`) or **Looks Legit** (`BUY_USED`). While it works, the page shows Vouch's and plain Gemini's reasoning live, side by side; afterwards, **Show How Vouch Decided** lists every step and tool call with its finding.

### Task 1 — Jeep Wrangler, Ships by Carrier ($18,500)
- **Steps:** Under **Try a Demo**, click the **1. Jeep Wrangler, Ships by Carrier ($18,500)** button, then click **Check Listing**.
- **Input:** a short ad for a 2015 Jeep Wrangler that "can ship", and a chat where the seller names the carrier, Old Thirty Transport.
- **Expected Output:**
  - `verdict`: `BUY_USED` (**Looks Legit**), with reasons citing what the investigator found about the carrier (for example, that it is a real, registered transport company).
  - Any flags show as **Caution**, never Red Flag, and a **Check Before Paying** card lists what to confirm before sending money.
  - Plain Gemini, given the same ad and chat, says Run.

### Task 2 — Riding Lawn Mower, Ships by Freight ($1,200)
- **Steps:** Under **Try a Demo**, click the **2. Riding Lawn Mower, Ships by Freight ($1,200)** button, then click **Check Listing**.
- **Input:** a short ad for a riding mower that "can ship", and a chat where the seller names Great Lakes Transport Solution (greatlakestransport.com).
- **Expected Output:** `verdict`: `BUY_USED` (**Looks Legit**), with cautions and the **Check Before Paying** card. The investigator looks up the freight company and its website.

### Task 3 — Cargo Trailer from a Dealer ($5,200)
- **Steps:** Under **Try a Demo**, click the **3. Cargo Trailer from a Dealer ($5,200)** button, then click **Check Listing**.
- **Input:** an ad for a Haul Mark cargo trailer sold by "Trailer Barn LLC", and a chat where the seller gives trailerbarnllc.com.
- **Expected Output:**
  - `verdict`: `RUN_BUY_NEW` (**Run**), with reasons citing what the investigator found about the business and its website (for example, how new the domain is, or scam reports naming it). Plain Gemini says Looks Legit.
  - **Price Check** shows new trailers from real stores through Shopify Shop MCP, with an **Approve & Create Shopify Checkout** button (human approval; `POST /api/checkout` requires `user_confirmed=true`).
  - **Suggested reply:** a copy-paste message for the seller.
- **Then continue the conversation:** click **Mark as Sent**, type a new seller reply in the composer and press Enter. Vouch re-checks only the chat (listing pricing is reused) and highlights the exact sentence that is a red flag.
- **Also try:** **Paste Chat** (paste a whole conversation, check the Seller/Me labels) or **Screenshots** (upload Messenger/iMessage screenshots; right-side bubbles are read as you).

## Evaluation

Full write-up, with example cases and every number: [EVALUATIONS.md](EVALUATIONS.md). Baseline: plain Gemini, the same model (`gemini-4-neon`) given the same listing text, price, URL, and chat, with no tools. Both answer only **Run** or **Looks Legit**.

| Test set | Cases | Plain Gemini | Vouch |
| :--- | :---: | :---: | :---: |
| A. Business Websites: Testing Fake-Store Detection | 42 (19 scams, 23 honest) | 40/42 | **42/42** |
| B. Identical Ads: Testing Seller Lookups | 32 (16 scams, 16 honest) | 19/32 | **31/32** |
| C. Pet Photos: Testing Reverse Image Search | 62 (49 scams, 13 honest) | 29/62 | **60/62** |
| D. Non-Marketplace Scams: Testing the Scope Check | 7 (all out of scope) | — | **7/7** |

Open **`/examples`** in the app for the Set B examples (identical ads), with Vouch's and plain Gemini's answers and the investigator's findings.

### How the eval files are named

```
eval/sets/
  test/
    test_a_business_websites.json       42  (19 scam / 23 honest)
    test_b_identical_ads.json           32  (16 / 16)
    test_c_pet_photos.json              62  (49 / 13)
    test_d_non_marketplace_scams.json    7  (the r/Scams posts)

eval/results/   (the runs reported above)
  test_a_business_websites__vouch__run1.json
  test_a_business_websites__vouch__run1_rerun1.json      (the 4 cases that crashed in run 1, rerun)
  test_a_business_websites__plain_gemini__run1-3.json
  test_b_identical_ads__vouch__run1.json
  test_b_identical_ads__vouch__run1_rerun1.json          (the 9 cases that crashed in run 1, rerun)
  test_b_identical_ads__vouch__run1_rerun2.json          (the 2 that crashed again, rerun)
  test_b_identical_ads__plain_gemini__run1-3.json
  test_c_pet_photos__vouch__run1.json
  test_c_pet_photos__plain_gemini__run1.json
  test_d_non_marketplace_scams__vouch__run1.json
```

Case ids: `a_s01…`/`a_h01…`, `b_s01…`/`b_h01…`, `c_s01…`/`c_h01…`, `d_01…` (s = scam, h = honest). Images are in `eval/images/<set>/`.

---

## Local Development

```bash
pip install -r requirements.txt
cp .env.example .env
# Set LLM_API_KEY in .env (default model: gemini-4-neon)
uvicorn app.main:app --reload --port 8080
```

Open `http://localhost:8080` in your browser, or verify health at `GET http://localhost:8080/health`.

## Running Tests & Evaluation Benchmark

```bash
# Unit & integration tests (offline, no API key needed)
python3 -m unittest discover -s tests -v

# Live evals (need LLM_API_KEY). Results are written to eval/results/ by the naming scheme above.
python3 eval/run_vouch.py --sets test_c_pet_photos --name test_c_pet_photos__vouch__run1
python3 eval/run_plain_gemini.py --sets test_c_pet_photos --runs 1 --binary --name test_c_pet_photos__plain_gemini__run1
```

## API

| Endpoint | Purpose |
| :--- | :--- |
| `POST /api/thread/analyze` | `{listing, turns[], context?}` → verdict, audits, price, `suggested_reply`, `watch_for`, and `context` to send back next time. |
| `POST /api/thread/analyze/stream` | Same as above, streamed as NDJSON: each step, tool call and thought summary as it happens, then the final result. The app uses this to show Vouch's reasoning live. |
| `POST /api/plain-verdict` | Plain Gemini's answer (Run or Looks Legit) for the same listing and chat, with no tools. |
| `POST /api/plain-verdict/stream` | Same as above, streamed with plain Gemini's thought summaries. |
| `POST /api/chat/parse` | `{text?, images[]?, seller_name?}` → speaker-labeled `turns[]` for the user to review. |
| `POST /api/analyze` | Listing-only analysis (original endpoint, same pipeline with no chat). |
| `POST /api/fetch-listing` | Import a public listing page from its URL. |
| `POST /api/checkout` | Shopify guest checkout; rejected unless `user_confirmed=true`. |

Paid endpoints are rate-limited per IP (`RATE_LIMIT_PER_MIN`, default 30).

## Deploying to Google Cloud Run

The app runs as the Cloud Run service `vouch-ai` (region `us-east1`), built from the `Dockerfile`. A Cloud Build trigger redeploys it on every push to `main` (`cloudbuild.yaml`), keeping its settings. Access is limited to Columbia accounts with Identity-Aware Proxy.

First deploy, by hand:

```bash
gcloud beta run deploy vouch-ai \
  --source . \
  --region us-east1 \
  --no-allow-unauthenticated --iap \
  --memory 1Gi --timeout 300 \
  --set-env-vars LLM_API_KEY="$LLM_API_KEY",WEB_RISK_API_KEY="$WEB_RISK_API_KEY",VISION_API_KEY="$VISION_API_KEY",LLM_MODEL="gemini-4-neon",GUARD_MODEL="gemini-4-hydrogen"

gcloud beta iap web add-iam-policy-binding --resource-type=cloud-run \
  --service=vouch-ai --region=us-east1 \
  --member=domain:columbia.edu --role=roles/iap.httpsResourceAccessor
```
