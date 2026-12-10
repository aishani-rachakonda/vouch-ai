### 1. The User

As a first-time buyer on Facebook Marketplace, I want to know whether a listing and its seller are safe before I send any money, so that I can decide to buy, negotiate, or walk away without losing money to a scam.


### 2. Design

A first-time buyer finds what looks like a great deal. The listing looks fine and the seller replies quickly and kindly. Then comes the ask: a 10% deposit "so I know you're serious," before they've even seen it. Something feels off, but they've never bought here before and don't know what a shady seller sounds like. The deal feels too good to lose, and maybe too good to be true. That's where Vouch comes in.

Vouch is a multi-agent system for marketplace listings. It takes the price, description, photos, link and the chat with the seller, and sends it to four sub-agents running in parallel. A listing auditor and a conversation auditor read the ad and every seller message and raise red flags. A price agent searches Shopify's live catalog through the Shop MCP server to find what the same product costs new. A fourth investigator agent pulls the seller's domain registration record (RDAP) to see how old the website is. It checks the link against Google Web Risk for phishing and malware. It runs grounded Google searches for complaints and fraud reports about the business, reads the seller's own pages, and runs a reverse image search to see if the photos were taken from somewhere else on the web. Vouch also matches the listing against a playbook of common scam patterns. All the agents' findings meet at the end, go through a fact-check, and then a judge weighs everything to decide whether the listing is genuine or a scam. Vouch reads and makes a decision. The only thing it can create is a Shopify checkout for the new item, in case the buyer decided to purchase a new item, instead of a second-hand one.

![Vouch architecture](docs/architecture.png)

### Evaluation

For this agent, evaluation was conducted at 3 stages of development using various datasets. First, while building the base agent (four sub-agents, a judge, and their suite of tools), I kept tuning it on development datasets. Once it was built, I collected new test sets, froze them, and evaluated it against plain Gemini (same model, same input, no tools). In the next stages I added features and kept evaluating, on the same frozen sets or on new frozen sets built for each feature. The full details are in [EVALUATIONS.md](EVALUATIONS.md).

The scams come from real victim reports (BBB Scam Tracker, PetScams.com's scam list, and r/Scams posts), and the honest sellers are BBB-accredited or long-established businesses. Each set was run 3 times, and the majority answer counts.

<div align="center">

| Test Set | Cases | Accuracy (Plain Gemini) | Accuracy (Vouch) |
|:---|:---:|:---:|:---:|
| A. Business Websites: Testing Fake-Store Detection | 42<br>(19 scam, 23 honest) | 36/42 (86%) | 40/42 (95%) |
| B. Identical Ads: Testing Seller Lookups | 32<br>(16 scam, 16 honest) | 16/32 (50%) | 29/32 (91%) |
| C. Pet Photos: Testing Reverse Image Search | 62<br>(49 scam, 13 honest) | 31/62 (50%) | 55/62 (89%) |
| D. Non-Marketplace Scams: Testing the Scope Check | 7 | — | 7/7 (100%) |

</div>

Correct means a scam was told to run, an honest seller was not called a scam or overpriced, and a Set D case was called out of scope.

These evaluations prove that Vouch does a far better job than a plain LLM at identifying whether a listing is a scam or not.

### 4. Token Cost

A full check of a listing takes about a minute and costs **about $0.12–0.17**:

- **Gemini (gemini-4-neon):** about 25,000 tokens, mostly input, at $3 per million input tokens and $15 per million output, so $0.09–0.13 per check.
- **Grounded Google Search:** about 2 searches per check. The first 5,000 a month are free, then $14 per 1,000, so about $0.03 per check.
- **Cloud Vision Web Detection (reverse image search):** the first 1,000 images a month are free, then $3.50 per 1,000 images. Vouch searches every photo, up to 3, so that's $0.0035–0.0105 per check.
- **Google Web Risk (URL lookup):** the first 100,000 calls a month are free, then $0.50 per 1,000 calls. Vouch makes about 0.5–1 call per check, so about $0.0005 per check. It's effectively free at this scale.
- **Domain lookups and VIN decoding:** free public services.

### 5. Metrics

- **Scams missed:** buyers who report being scammed after Vouch said the listing looked fine. This is the worst failure, because the buyer trusted Vouch and lost money.
- **Honest sellers accused:** listings Vouch said to run from that users report were real. Too many of these and buyers lose good deals and stop trusting the verdict.
- **Whether buyers use the guidance:** how often they copy the suggested reply and come back with the seller's next message. That shows Vouch is guiding the whole conversation, not just giving one answer.

### 6. Risks

- **How well plain Gemini would do.** I was quite surprised at how well plain Gemini performed on its own. I didn't expect it to do as well as it did: on real business websites it got 86% right, with no tools at all. That made me wonder whether the tools were worth it. The answer showed up where reading isn't enough: on identical ads and on clean pet ads, plain Gemini dropped to 50%, a coin flip, while Vouch stayed around 90%.

- **Reverse image search.** I wasn't really sure how it would work. Honest breeders post the same photos on many sites too, so a match alone doesn't mean a scam. It worked well: Vouch caught 32 of the 34 pet scams whose photos had been taken from somewhere else, and didn't accuse a single honest breeder.
