# Vouch — Buyer's Copilot for Marketplace & Craigslist

**Deployed Cloud Run URL:** https://vouch-ai-41122305755.us-east1.run.app (sign in with a Columbia account)

Vouch protects people buying secondhand on Facebook Marketplace, Craigslist and OfferUp. It works in two stages:

1. **Before you message:** paste or import a listing. Vouch checks the ad for scam patterns, prices it against new retail (Shopify Shop MCP, with Google Search as a fallback), and writes a **first message that tests the seller** (ask to see it in person, pay after checking it, plus one question only the real owner can answer).
2. **While you talk:** paste each seller reply (or the whole chat, or screenshots) into the chat panel. Vouch re-checks the conversation, highlights the exact sentence that is a red flag, and suggests your next reply.

Why the chat matters: on a holdout set built from real BBB Scam Tracker reports, the scam was almost always in the seller's messages, not in the ad (see [Evaluation](#evaluation)).

---

## How it works

![How Vouch works: you paste a listing; it is matched to known scams and checked for scope; four sub-agents (listing auditor, conversation auditor, price agent, investigator agent) check it in parallel; a fact check drops unsupported flags; a judge decides the verdict.](docs/architecture.png)

- **Investigator agent** (`app/investigator.py`, `app/tools.py`): a Gemini function-calling loop that decides what to check about the businesses, websites, and third parties behind a listing (no checks for a private seller with nothing to look up), follows leads (search a name → find its site → check the domain's age → read its contact page), and returns facts with sources. Up to 8 tool calls / 75 s.
- **Auditors** (`gemini-4-neon`) flag scam behavior in the listing and the seller's messages against a shared category policy (`app/policy.py`), each with an exact quote.
- **Claim checker** (`gemini-4-hydrogen`, low thinking, re-checks unsure claims at high thinking) labels each flag as really present, negated, or only reported.
- **Judge** (`gemini-4-neon`): no fixed verdict rules. It sees the listing, chat, flags, price check, and the investigator's facts as plain observations, decides the verdict, and must cite the facts behind it. Python only removes quotes that aren't really in the text, and supplies a fallback verdict if the model returns none.
- **Safety:** every URL from a listing or chat is fetched through `app/netguard.py` (public IPs and standard ports only, every redirect re-checked, size/time caps). API keys travel in headers, not URLs.

---

## Concept-to-File Mapping

| Concept (group) | What it does here | Files |
| :--- | :--- | :--- |
| **Tool-using agent** (Tools & Harnesses) | The investigator plans which external checks to run and in what order, and follows leads across tool results. | [app/investigator.py](app/investigator.py), [app/tools.py](app/tools.py) |
| **Third-party MCP server** (Coding Agents) | Shopify Shop MCP for live retail prices (`search_catalog`, `get_product`) and guest checkout (`create_checkout`). | [app/mcp_client.py](app/mcp_client.py), [app/agents.py](app/agents.py) |
| **Parallel fan-out** (Multi-Agent) | Listing auditor, conversation auditor, pricing agent, and investigator run concurrently. | [app/agents.py](app/agents.py) (`analyze_thread`) |
| **Generator/Critic** (Multi-Agent) | Auditors propose flags; the claim checker on a separate small model accepts or rejects each one. | [app/verifier.py](app/verifier.py) |
| **Dynamic reasoning effort** (Reasoning) | The claim checker re-asks only low-confidence claims at high thinking. | [app/verifier.py](app/verifier.py) |
| **Guardrails** (Tools & Harnesses) | Quote verification, seller-only attribution, URL fetch safety, rate limiting. | [app/guardrails.py](app/guardrails.py), [app/netguard.py](app/netguard.py), [app/main.py](app/main.py) |
| **RunContext / State** (Tools & Harnesses) | `ThreadContext` caches listing results and the investigation across chat turns. | [app/schemas.py](app/schemas.py), [app/agents.py](app/agents.py) |
| **Human-in-the-loop approval** (Tools & Harnesses) | Vouch never messages or pays: you copy the suggested reply, confirm imported chat speakers, and approve checkout in a modal. | [app/static/index.html](app/static/index.html), [app/main.py](app/main.py) |
| **Offline eval suite** (Evaluation) | Gold labels, deterministic checks, plain-LLM baseline, held-out set. | [eval/](eval/) |
| **Structured output** (Tools & Harnesses) | Every agent returns JSON validated into Pydantic models. | [app/schemas.py](app/schemas.py) |

---

## Grader Tasks & Expected Outputs

Each task is one click on a **Demo** button in the UI (they call the live `POST /api/thread/analyze` endpoint). Tasks 1–3 are listing-only; Task 4 is the chat copilot.

### Task 1 — Legit Steal (Breville Bambino Plus — $300, Astoria)
- **Input:** Used Breville Bambino Plus in Astoria, $300, seller offers in-person shot test and cash/Venmo at meetup.
- **Expected Output:**
  - `verdict`: `BUY_USED` (or `BUY_USED_VERIFY_IN_PERSON`)
  - `guardrail_triggered`: `null`
  - `scam_audit.active_fraud_signals`: `[]` (no hallucinated red flags)
  - `retail_benchmark`: Live Shop MCP retail comps (~$499.95 new), category-aware fair used range, tailored inspection questions, and a copy-paste negotiation DM.

### Task 2 — Overpriced Used (SHOKZ OpenRun New in Box — $130, UES)
- **Input:** SHOKZ OpenRun sealed in box on Upper East Side for $130 firm.
- **Expected Output:**
  - `verdict`: `OVERPRICED_BUY_NEW`
  - `guardrail_triggered`: `OVERPRICED_VS_RETAIL`
  - `negotiation_dm`: `null`
  - `retail_benchmark.products`: Verified Shop MCP new retail listings (~$129.95 with full warranty) with **"Approve & Create Shopify Checkout"** HITL button.

### Task 3 — Subtle Scam (Breville Barista Touch — $320, Zelle $50 Hold Deposit)
- **Input:** Breville Barista Touch Impress for $320, urgent move-out, asks for `$50 Zelle deposit to hold before pickup`, new account with 0 ratings.
- **Expected Output:**
  - `verdict`: `RUN_BUY_NEW`
  - `guardrail_triggered`: `HARD_FRAUD_SIGNAL`
  - `scam_audit.active_fraud_signals`: Contains the claim-checked (`verification: PRESENT`) verbatim quote `"$50 Zelle deposit to hold before pickup"` with severity `HARD`.
  - `negotiation_dm`: `null`
  - Displays verified Shop MCP retail alternatives with HITL checkout modal (`POST /api/checkout` requires `user_confirmed=true`).

### Task 4 — Clean Ad, Scam in the DMs (Barrel sauna — $2,800)
- **Steps:** Click **4. Clean Ad, Scam in DMs (Sauna)**. The listing text is normal; the seller's first reply asks for a 10% Zelle deposit before a viewing.
- **Expected Output:**
  - Chat panel (right): the seller bubble has a red outline, the deposit sentence is highlighted, and a "Red flag" note explains it. The panel pill says **RUN**.
  - `verdict`: `RUN_BUY_NEW`, `guardrail_triggered`: `HARD_FRAUD_SIGNAL_IN_CHAT`, `stage`: `CONVERSATION`.
  - **Suggested reply** card: a copy-paste boundary message (no payment before seeing the item) and a "Watch for next" list.
- **Then continue the conversation:** click **I sent this**, type a new seller reply in the composer (e.g. *"Ok no deposit. But I'm out of state, my movers have it, just pay them the delivery fee first."*) and press Enter. Vouch re-checks only the chat (listing pricing is reused, ~20–30s) and flags the new message.
- **Also try:** **Paste chat** (paste a whole conversation, check the Seller/Me labels, then *Add messages & check*) or **Screenshots** (upload Messenger/iMessage screenshots; right-side bubbles are read as you).

### Task 5 — Investigate a live listing link (fake golf-cart store)
- **Steps:** Paste `https://utvgolfcart.com/product/golf-cart-windshield-clear-folding/` into **Import a listing link**, click **Import URL**, then **Check listing** (about 60–90 s).
- **Expected Output:** `verdict`: `RUN_BUY_NEW`, with reasons citing facts the investigator found (e.g. the domain is only months old, the store's address belongs to a different business). The **What Vouch checked** panel lists each tool call (domain age, Google Web Risk, web searches, pages read) with sources.
- **Compare:** paste a real dealer's listing from [DEMO.md](DEMO.md) (e.g. #6, Kenfield Golf Cars); it is not accused.

## Evaluation

Full write-up, with example cases and every number: [EVALUATIONS.md](EVALUATIONS.md). Baseline: plain Gemini, the same model (`gemini-4-neon`) given the same listing text, price, URL, and chat, with no tools.

| Test set | Cases | Plain Gemini | Vouch (newest version run on it) |
| :--- | :---: | :---: | :---: |
| A. Business Websites: Testing Fake-Store Detection | 42 (19 scams, 23 honest) | 36/42 | **40/42** (playbooks, majority of 3 runs) |
| B. Identical Ads: Testing Seller Lookups | 32 (16 scams, 16 honest) | 16/32 | **29/32** (playbooks, majority of 3 runs) |
| C. Pet Photos: Testing Reverse Image Search | 62 (49 scams, 13 honest) | 31/62 | **55/62** (reverse image search, 1 run) |
| D. Non-Marketplace Scams: Testing the Scope Check | 7 (all out of scope) | — | **7/7** (scope check, 3 runs) |

Open **`/examples`** in the app for every test case with Vouch's and plain Gemini's answers and the investigator's findings (regenerate with `python3 eval/build_examples.py`).

### How the eval files are named

```
eval/sets/
  test/
    test_a_business_websites.json       42  (19 scam / 23 honest)
    test_b_identical_ads.json           32  (16 / 16)
    test_c_pet_photos.json              62  (49 / 13)
    test_d_non_marketplace_scams.json    7  (the r/Scams posts)
  dev/                                     (used for tuning, never reported)
    dev_real_businesses.json            42
    dev_bbb_reports.json                48
    dev_synthetic.json                  39

eval/results/<set>__<system>__run<N>.json
  systems: plain_gemini · vouch · vouch_playbooks · vouch_reverse_image
  e.g. test_a_business_websites__vouch_playbooks__run2.json
```

Case ids: `a_s01…`/`a_h01…`, `b_s01…`/`b_h01…`, `c_s01…`/`c_h01…`, `d_01…` (s = scam, h = honest). Dev cases: `dev_rb_…` (real businesses), `dev_bbb_…` (BBB reports), `dev_syn_…` (synthetic), with s = scam, h = honest, r = risky, o = overpriced (e.g. `dev_bbb_s01`). Each case keeps its earlier id in `old_id` ([eval/id_map.json](eval/id_map.json)). Images are in `eval/images/<set>/`. Older datasets and results are in the git history.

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
python3 eval/run_eval.py --sets test_a_business_websites --system vouch_playbooks --run 1
python3 eval/run_plain_llm.py --sets test_a_business_websites --runs 3
python3 eval/build_examples.py                                       # refresh the /examples page
```

## API

| Endpoint | Purpose |
| :--- | :--- |
| `POST /api/thread/analyze` | `{listing, turns[], context?}` → verdict, audits, price, `suggested_reply`, `watch_for`, and `context` to send back next time. |
| `POST /api/chat/parse` | `{text?, images[]?, seller_name?}` → speaker-labeled `turns[]` for the user to review. |
| `POST /api/analyze` | Listing-only analysis (original endpoint, same pipeline with no chat). |
| `POST /api/fetch-listing` | Import a public Craigslist / Marketplace URL. |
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
