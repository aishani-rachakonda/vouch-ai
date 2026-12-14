### 1.  The User  

As someone who's new to using Facebook Marketplace, before I transfer funds to another person, I would like as much information as possible to determine if what I'm planning to buy is a legitimate sale or not. I want to be able to buy, negotiate, or leave without losing money to a scam. 

### 2.  Design  

Someone new to Facebook Marketplace spots an attractive offer. After reading the ad, they contact the seller, who responds promptly and appears friendly. Then, things take a turn, and they are asked to pay a 10% deposit "as proof of intent". Not having purchased anything previously on Marketplace, the buyer has no idea what a suspicious seller may sound or act like. They aren't sure whether to take the deal or walk away from it. This is where Vouch comes in.  

Vouch is a multi-agent system which, when given the price, description, images, URL, and all messages to and from the seller, concurrently runs 4 sub-agents. Two of the sub-agents act as auditors, scrutinising all aspects of the ad and all correspondence with the seller. The third sub-agent queries the current price of equivalent items via Shopify, using the Shop MCP server. The last sub-agent investigates the seller using tools. It queries RDAP for the age of the domain associated with the seller's URL, queries Google Web Risk with the URL to detect any known malicious sites, performs one or more grounded searches for references to the company or product in question, visits the relevant sites, and performs a reverse image search on the images provided. All results are then cross-checked, and a final "judge" agent decides whether this is a legitimate post. Finally, Vouch will generate a Shopify order if appropriate. 

![Vouch architecture](docs/architecture.png)  

### 3. Evaluation  

I tuned and evaluated various iterations of Vouch on different data sets. For the final evaluation, I prepared 4 separate data sets, locked them down, and evaluated Vouch on each. I also evaluated plain Gemini on each data set, feeding the exact same information. In all cases, the underlying model was Gemini 4 Neon, and the only acceptable responses were Run or Looks Legit. See EVALUATIONS.md for more detail.  

All of the scam data was sourced from actual victims, from the BBB, PetScams.com, and various threads on r/Scams. The non-scam data was all from legitimate companies, some accredited with the BBB and most well established, with one or two fairly new. 

<div align="center">  

| Test Set | Number of Cases | Plain Gemini | Vouch | 
|:---|:---:|:---:|:---:|  
| A.  Business websites, to identify fake stores | 42 (19 scam, 23 non-scam) | 40 out of 42 (95%) | 42 out of 42 (100%) | 
| B.  Same ad, different sellers | 32 (16 scam, 16 non-scam) | 19 out of 32 (59%) | 31 out of 32 (97%) | 
| C.  Pet images | 62 (49 scam, 13 non-scam) | 29 out of 62 (47%) | 60 out of 62 (97%) | 
| D.  Other non-Marketplace scenarios | 7 | - | 7 out of 7 (100%) | 

</div>

To be correct, a scam listing should return "Run" in the response, an honest seller should return "Looks Legit", and an irrelevant case should be labeled as out of scope.

This data shows that Vouch is far superior to any plain LLM when evaluating if something is a scam listing or not.

### 4. Token Cost

It costs about $0.13 - 0.18 to fully check a listing, taking about a minute:

**- Gemini (gemini-4-neon):** Roughly 30,000 tokens for a check, mostly input tokens. $3 per million input tokens and $15 per million output tokens = $0.10 - 0.14 per check.

**- Grounded Google Search:** Two searches per check on average. The first 5000 searches per month are free, then $14 per 1000 = approx. $0.03 per check.

**- Cloud Vision Web Detection (reverse image search):** The first 1000 images per month are free, then $3.50 per 1000 images = $0.0035 - 0.0105 per check as Vouch checks up to 3 photos per listing.

**- Google WebRisk (URL lookup):** First 100,000 calls/month are free, with subsequent calls costing $0.50 per thousand. Vouch performs about 0.5–1 call per check, costing only about $0.0005 per check—which is close enough to zero for us. In other words: effectively free at this scale.

**- Domain lookups and VIN decoding:** these are public services; free to all. 

### 5. Metrics

**- Scams missed:** Buyers report being scammed despite Vouch’s having said things looked fine. This is the most severe failure mode. It means the buyer trusted Vouch’s verdict and lost money.

**- Honest sellers accused:** Vouch flags honest listings as scams. If this happens frequently enough, it’s a disincentive for potential buyers to trust Vouch’s verdicts.

**- Buyers following the guidance:** Measure how often buyers copy the suggested reply from Vouch and return with the next message from the seller. This tells us whether Vouch is successfully being used to guide the buyer-seller conversation, rather than just to provide a one-off answer.

### 6 Risk

**- How well plain Gemini would do.** Plain Gemini did much better than I expected on evaluation set A, real business websites reported on BBB. Without any tool, it correctly identified 95% of scam ads. I almost thought the tools were redundant. I believe it is very likely that Gemini models were trained on web data and were able to recognize scams reported on BBB from memory. That was why, for the next two evaluation sets, set B and set C, I removed obvious tells so that just reading the listing would be insufficient; the agent would have to look up the URL and perform a reverse-image search. After that, plain Gemini dropped to 59% (about a coin flip), and 47%, respectively, while Vouch stayed at 97%.

**- Reverse image search.** I had no idea what to expect from reverse image searches, because even honest breeders post the same pictures many times. Finding a match was no confirmation of a scam. But it worked pretty well - Vouch caught all 34 pet scams that used a stolen photo, and falsely flagged only 1 out of the 13 honest breeders.
