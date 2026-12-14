### 1. The User

As a first-time buyer on Facebook Marketplace, I want to know whether a listing and its seller are safe before I send any money, so that I can decide to buy, negotiate, or walk away without losing money to a scam.


### 2. Design

A first-time buyer finds what looks like a great deal. The listing looks fine and the seller replies quickly and kindly. Then comes the ask: a 10% deposit "so I know you're serious," before they've even seen it. Something feels off, but they've never bought here before and don't know what a shady seller sounds like. The deal feels too good to lose, and maybe too good to be true. That's where Vouch comes in.

Vouch is a multi-agent system for marketplace listings. It takes the price, description, photos, link and the chat with the seller, and sends it to four sub-agents running in parallel. A listing auditor and a conversation auditor read the ad and every seller message and raise red flags. A price agent searches Shopify's live catalog through the Shop MCP server to find what the same product costs new. A fourth investigator agent pulls the seller's domain registration record (RDAP) to see how old the website is. It checks the link against Google Web Risk for phishing and malware. It runs grounded Google searches for complaints and fraud reports about the business, reads the seller's own pages, and runs a reverse image search to see if the photos were taken from somewhere else on the web. Vouch also matches the listing against a playbook of common scam patterns. All the agents' findings meet at the end, go through a fact-check, and then a judge weighs everything to decide whether the listing is genuine or a scam. Vouch reads and makes a decision. The only thing it can create is a Shopify checkout for the new item, in case the buyer decided to purchase a new item, instead of a second-hand one.

![Vouch architecture](docs/architecture.png)

### Evaluation

While building Vouch, I tuned it on separate development sets. To evaluate it, I collected new test sets, froze them, and ran Vouch on all four, compared against plain Gemini (same model, same input, no tools). Both use Gemini 4 Neon, and both answer only **Run** or **Looks Legit**. The full details are in [EVALUATIONS.md](EVALUATIONS.md).

The scams come from real victim reports (BBB Scam Tracker, PetScams.com's scam list, and r/Scams posts), and the honest sellers are real businesses: BBB-accredited, long-established, or young but real.

<div align="center">

| Test Set | Cases | Accuracy (Plain Gemini) | Accuracy (Vouch) |
|:---|:---:|:---:|:---:|
| A. Business Websites: Testing Fake-Store Detection | 42<br>(19 scam, 23 honest) | 40/42 (95%) | 42/42 (100%) |
| B. Identical Ads: Testing Seller Lookups | 32<br>(16 scam, 16 honest) | 19/32 (59%) | 31/32 (97%) |
| C. Pet Photos: Testing Reverse Image Search | 62<br>(49 scam, 13 honest) | 29/62 (47%) | 60/62 (97%) |
| D. Non-Marketplace Scams: Testing the Scope Check | 7 | — | 7/7 (100%) |

</div>

Correct means a scam got Run, an honest seller got Looks Legit, and a Set D case was called out of scope.

These evaluations show that Vouch does a far better job than a plain LLM at identifying whether a listing is a scam or not.

### 4. Token Cost

A full check of a listing takes about a minute and costs **about $0.13–0.18**:

- **Gemini (gemini-4-neon):** about 30,000 tokens, mostly input, at $3 per million input tokens and $15 per million output, so $0.10–0.14 per check.
- **Grounded Google Search:** about 2 searches per check. The first 5,000 a month are free, then $14 per 1,000, so about $0.03 per check.
- **Cloud Vision Web Detection (reverse image search):** the first 1,000 images a month are free, then $3.50 per 1,000 images. Vouch searches every photo, up to 3, so that's $0.0035–0.0105 per check.
- **Google Web Risk (URL lookup):** the first 100,000 calls a month are free, then $0.50 per 1,000 calls. Vouch makes about 0.5–1 call per check, so about $0.0005 per check. It's effectively free at this scale.
- **Domain lookups and VIN decoding:** free public services.

### 5. Metrics

- **Scams missed:** buyers who report being scammed after Vouch said the listing looked fine. This is the worst failure, because the buyer trusted Vouch and lost money.
- **Honest sellers accused:** listings Vouch said to run from that users report were real. Too many of these and buyers lose good deals and stop trusting the verdict.
- **Whether buyers use the guidance:** how often they copy the suggested reply and come back with the seller's next message. That shows Vouch is guiding the whole conversation, not just giving one answer.

### 6. Risks

- **How well plain Gemini would do.** I was quite surprised at how well plain Gemini performed on its own. I didn't expect it to do as well as it did: on items from real business websites it got 95% right, with no tools at all. That made me wonder whether the tools were worth it. The answer showed up where reading isn't enough: on identical ads and on clean pet ads, plain Gemini dropped to 59% and 47%, about a coin flip, while Vouch stayed at 97%.

- **Reverse image search.** I wasn't really sure how it would work. Honest breeders post the same photos on many sites too, so a match alone doesn't mean a scam. It worked well: Vouch caught all 34 pet scams whose photos had been taken from somewhere else, and accused only 1 of the 13 honest breeders.
