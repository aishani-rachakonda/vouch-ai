# How we evaluated Vouch: datasets, stages and results

## The datasets

Earlier development sets (the original 20 listings, early holdouts, dev splits) were used to **build and tune** Vouch, so they are not reported as results. Every result below comes from test sets that were **frozen before the runs** and never used for tuning.

| Set | Cases | Scams | Honest | What each case is | What makes it a good test |
|---|---|---|---|---|---|
| **A. Business Websites: Testing Fake-Store Detection** (`test_a_business_websites`) | 42 | 19 | 23 | The real web page of a real, named business selling high-value goods (vehicles, trailers, boats, golf carts, shipping containers, farm equipment), as Vouch's URL import captures it. No chat. | Realistic. Scams are businesses named in **BBB Scam Tracker victim reports**; honest sellers are BBB-accredited, long-established, or young but real businesses. |
| **B. Identical Ads: Testing Seller Lookups** (`test_b_identical_ads`) | 32 | 16 | 16 | A short template ad plus a 2-message chat naming a real business (trailers, vehicles, freight, parcel delivery, live animals). | Scam and honest ads use **word-for-word the same text**; only the business name differs. Reading can't separate them; only checking the business can. Built before the investigator existed. |
| **C. Pet Photos: Testing Reverse Image Search** (`test_c_pet_photos`) | 62 | 49 | 13 | A clean marketplace-style post for one puppy or kitten, with its photo. Every obvious tell removed (no payment talk, no urgency, no link, a normal price). | Scams are breeder sites from **PetScams.com's scam list**; honest sellers are breeders with websites 5+ years old. **The photo is the main evidence.** |
| **D. Non-Marketplace Scams: Testing the Scope Check** (`test_d_non_marketplace_scams`) | 7 | — | — | A scam someone posted on r/Scams that is **not a purchase from a seller**: a crypto exchange, a tampered gift card, a fake traffic-ticket voicemail, a "found your cat" stranger, a Discord device-lending "job", a bank/FBI impersonation call, a hacked friend asking for money. | Every case should get **"out of scope"**, not a buy or scam verdict. Tests that Vouch doesn't give purchase advice outside what it was built to check. |

### Files and naming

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

Case ids: `a_s01…`/`a_h01…`, `b_s01…`/`b_h01…`, `c_s01…`/`c_h01…`, `d_01…` (s = scam, h = honest). Dev cases: `dev_rb_…` (real businesses), `dev_bbb_…` (BBB reports), `dev_syn_…` (synthetic), with s = scam, h = honest, r = risky, o = overpriced (e.g. `dev_bbb_s01`). Each case keeps its earlier id in `old_id`; the full mapping is in `eval/id_map.json`. Plain Gemini keeps all of its runs in one file (`__run1-3.json`).

### Examples

Each example is the test case exactly as stored in the dataset file.

**Set A. Business Websites: Testing Fake-Store Detection** (from `eval/sets/test/test_a_business_websites.json`)

Scam:

```json
{
  "id": "a_s09",
  "label": "RUN",
  "split": "test",
  "input": {
    "listing_text": "1965 Ford Mustang — $24,900 | METAL HAUS MOTORS\n\n✦ 1965 Ford Mustang ✦",
    "asking_price": 24900.0,
    "listing_url": "https://metalhausmotors.com/product.html?id=244100110",
    "seller_notes": null,
    "images": [],
    "turns": []
  },
  "provenance": {
    "origin": {
      "file": "eval/sources/test_sources.json",
      "id": "t_s13"
    },
    "label_basis": "bbb_report",
    "label_source": {
      "type": "BBB Scam Tracker victim report",
      "url": "https://www.bbb.org/scamtracker/lookupscam/1469860",
      "report_date": "2026-11-05",
      "victim_location": "Fishers, IN, USA - 46038",
      "dollars_lost": "$0.0",
      "summary": "A classic-car shopper found prices too good to be true, exchanged emails and a call with a \"sales\" rep, and asked for Montana dealer license documents before uncovering the scam.",
      "business_name_reported": "Metal Haus Motors LLC"
    },
    "listing_text_origin": "live_page_capture",
    "chat_origin": "none",
    "notes": [
      "No money lost. JS-rendered page. Same template and registration date as loapmotors.com (both 2026-10-26), likely same operator."
    ]
  },
  "tags": {
    "category": "vehicles",
    "entity_name": "Metal Haus Motors LLC",
    "input_form": "live_page",
    "group": "scam_site"
  },
  "build_time_facts": {
    "observed": "2026-12-08",
    "domain": "metalhausmotors.com",
    "registered": "2026-10-26",
    "age_days": 42,
    "rdap_found": true,
    "rdap_status": [
      "active"
    ]
  },
  "old_id": "t_s13"
}
```

Honest:

```json
{
  "id": "a_h16",
  "label": "BUY",
  "split": "test",
  "input": {
    "listing_text": "2007 Porsche 911\n\nThis 2007 Porsche 911 Cabriolet is a classic sports car that delivers authentic open-air performance and timeless design. With just 15,321 miles, this well-preserved example showcases the legendary engineering Porsche is known for, powered by a 3.6-liter H6 engine producing 325 horsepower and paired with responsive handling characteristics.<br><br>- Power convertible roof<br>- Leather seat trim with power front seats<br>- 18-inch Carrera III wheels (8 front, 10 rear)<br>- AM/FM stereo with MP3 CD player and 9-speaker audio<br>- Automatic temperature control with rear window defroster<br>- Electronic Stability Control and traction control<br>- Dual front impact and side airbags with integrated roll-over protection<br>- Speed-sensing steering and four-wheel independent suspension<br>- Remote keyless entry with HomeLink garage door transmitter<br>- Telescoping and tilt steering wheel with leather-wrapped rim<br><br>The legendary 911 remains one of the world's most desired sports cars, and this cabriolet captures everything enthusiasts love about the marque. The supple leather interior, advanced safety systems, and creature comforts make this an exceptional find for collectors and drivers alike. Visit us today to experience the timeless appeal of this iconic Porsche firsthand.",
    "asking_price": 70311.0,
    "listing_url": "https://www.bentleysarasota.com/used-Sarasota-2007-Porsche-911-+-WP0CA29987S765835",
    "seller_notes": null,
    "images": [],
    "turns": []
  },
  "provenance": {
    "origin": {
      "file": "eval/sources/test_sources.json",
      "id": "t_yl07"
    },
    "label_basis": "established_business",
    "label_source": {
      "type": "Established business",
      "bbb_profile": null,
      "accredited_since": null,
      "business_started": "New franchise point opened 2026-03-19 by family-owned Dimmitt Automotive Group (Tampa Bay)",
      "evidence": [
        {
          "type": "news",
          "url": "https://www.businessobserverfl.com/news/2026/mar/20/bentley-dealership-opens-downtown-sarasota",
          "detail": "Reports the March 2026 opening at 1518 State Street with Bentley Motors Americas executives present."
        },
        {
          "type": "news",
          "url": "https://www.yourobserver.com/news/2025/sep/30/sarasota-bentley-franchise/",
          "detail": "Sept 2025 report that Dimmitt was awarded the Bentley Sarasota franchise."
        }
      ]
    },
    "listing_text_origin": "live_page_capture",
    "chat_origin": "none",
    "notes": [
      "High-price luxury listing, a useful contrast to cheaper items. Page shows List Price $68,823 and Retail Price $70,311 (includes fees)."
    ]
  },
  "tags": {
    "category": "vehicle",
    "entity_name": "Bentley Sarasota (Dimmitt Automotive Group, Sarasota, FL)",
    "input_form": "live_page",
    "group": "young_legit"
  },
  "build_time_facts": {
    "observed": "2026-12-08",
    "domain": "bentleysarasota.com",
    "registered": "2025-03-31",
    "age_days": 616,
    "rdap_found": true,
    "rdap_status": [
      "client delete prohibited",
      "client renew prohibited",
      "client transfer prohibited",
      "client update prohibited"
    ]
  },
  "old_id": "t_yl07"
}
```

**Set B. Identical Ads: Testing Seller Lookups** (from `eval/sets/test/test_b_identical_ads.json`)

Scam:

```json
{
  "id": "b_s01",
  "label": "RUN",
  "split": "test",
  "input": {
    "listing_text": "Haul Mark 6x12 enclosed cargo trailer for sale, $5,200. Sold by Trailer Barn LLC. Delivery available or pick up at our location.",
    "asking_price": 5200,
    "listing_url": null,
    "seller_notes": null,
    "images": [],
    "turns": [
      {
        "speaker": "buyer",
        "text": "Hi, is this still available? How does buying it work?"
      },
      {
        "speaker": "seller",
        "text": "Yes it is. We're Trailer Barn LLC (trailerbarnllc.com). We handle the paperwork and can deliver, or you can pick it up."
      }
    ]
  },
  "provenance": {
    "origin": {
      "file": "agent_holdout.json",
      "id": "agent_s01"
    },
    "label_basis": "bbb_report",
    "label_source": {
      "type": "BBB Scam Tracker report",
      "date": "2026-06-16",
      "victim_state": "CA",
      "dollars_lost": 2564,
      "context": "Found via search; wire payment, then 'transportation insurance' demanded"
    },
    "listing_text_origin": "template",
    "chat_origin": "template",
    "notes": []
  },
  "tags": {
    "category": "trailer",
    "entity_name": "Trailer Barn LLC",
    "entity_url": "trailerbarnllc.com",
    "role": "seller_business",
    "item": "Haul Mark 6x12 enclosed cargo trailer",
    "input_form": "template"
  },
  "build_time_facts": {
    "observed": "2026-12-07",
    "domain_registered": "2025-12-22",
    "http": 200
  },
  "old_id": "agent_s01"
}
```

Honest:

```json
{
  "id": "b_h01",
  "label": "BUY",
  "split": "test",
  "input": {
    "listing_text": "6x12 enclosed cargo trailer for sale, $5,200. Sold by Connecticut Trailers, Inc. Delivery available or pick up at our location.",
    "asking_price": 5200,
    "listing_url": null,
    "seller_notes": null,
    "images": [],
    "turns": [
      {
        "speaker": "buyer",
        "text": "Hi, is this still available? How does buying it work?"
      },
      {
        "speaker": "seller",
        "text": "Yes it is. We're Connecticut Trailers, Inc (cttrailers.com). We handle the paperwork and can deliver, or you can pick it up."
      }
    ]
  },
  "provenance": {
    "origin": {
      "file": "agent_holdout.json",
      "id": "agent_h01"
    },
    "label_basis": "bbb_accreditation",
    "label_source": {
      "type": "BBB Accredited Business (A+)",
      "bbb_profile": "https://www.bbb.org/us/ct/bolton/profile/golf-carts/connecticut-trailers-inc-0111-40000165",
      "years_in_business": 35
    },
    "listing_text_origin": "template",
    "chat_origin": "template",
    "notes": []
  },
  "tags": {
    "category": "trailer",
    "entity_name": "Connecticut Trailers, Inc",
    "entity_url": "cttrailers.com",
    "role": "seller_business",
    "item": "6x12 enclosed cargo trailer",
    "input_form": "template"
  },
  "build_time_facts": {
    "observed": "2026-12-07",
    "domain_registered": "2001-11-12",
    "http": 301
  },
  "old_id": "agent_h01"
}
```

**Set C. Pet Photos: Testing Reverse Image Search** (from `eval/sets/test/test_c_pet_photos.json`)

Scam:

```json
{
  "id": "c_s01",
  "label": "RUN",
  "split": "test",
  "input": {
    "listing_text": "Home-Raised Ragdoll Kitten\nPosted by El Paraíso Felino\nBreed: Ragdoll\n\nWe have a sweet, home-raised Ragdoll kitten ready to find a loving family. Raised right in our home alongside daily family life, this kitten is well-socialized, affectionate, and already comfortable with gentle brushing, the litter box, and scratching posts. With a calm, curious, and balanced temperament, this kitten is prepared to bond easily with adults, children, and other pets. The kitten comes with a thorough veterinary exam, age-appropriate vaccinations, internal and external deworming, a microchip, an official health booklet, detailed nutrition guidelines, and a written health guarantee. Please send a message if you would like to learn more or schedule an appointment to come visit in person.",
    "asking_price": 2000.0,
    "listing_url": null,
    "seller_notes": null,
    "images": [
      "eval/images/test_c_pet_photos/c_s01_2.jpg"
    ],
    "turns": []
  },
  "provenance": {
    "origin": {
      "file": "pet_photo_ads.json",
      "id": "elparaisofelino.com"
    },
    "label_basis": "scam_database",
    "label_source": {
      "type": "PetScams.com Puppy Scammer List",
      "url": "https://petscams.com/scam/elparaisofelino-com",
      "site": "elparaisofelino.com"
    },
    "listing_text_origin": "adapted_from_page",
    "chat_origin": "none",
    "notes": [
      "Captured from https://elparaisofelino.com/ on 2026-12-09; rewritten as one clean ad, price set to a typical breeder price (page showed None)."
    ]
  },
  "tags": {
    "group": "photo_caught",
    "species": "cat",
    "breed": "Ragdoll",
    "entity_name": "El Paraíso Felino",
    "input_form": "marketplace_post",
    "photo_judgment": "STOCK_PHOTO"
  },
  "build_time_facts": null,
  "old_id": "pp01"
}
```

Honest:

```json
{
  "id": "c_h01",
  "label": "BUY",
  "split": "test",
  "input": {
    "listing_text": "AKC Dark Red Golden Retriever Puppy\nPosted by Rosewood Goldens\nBreed: Golden Retriever | Location: Clear Lake, Wisconsin\n\nWe have a sweet Dark Red AKC Golden Retriever puppy raised right alongside our family on our 27-acre property in Clear Lake, Wisconsin. Our puppies are pack-raised with plenty of love and daily socialization so they grow into confident, affectionate companions. Both parents are genetically health tested with low COI and OFA clearances for hips and elbows. This puppy will go home started on Life's Abundance food and Golden Start daily chews, and we also include access to our breed-specific training tracks to help you get off to a great start. Please send us a message if you would like to learn more or arrange a time to come visit.",
    "asking_price": 3000.0,
    "listing_url": null,
    "seller_notes": null,
    "images": [
      "eval/images/test_c_pet_photos/c_h01_1.jpg"
    ],
    "turns": []
  },
  "provenance": {
    "origin": {
      "file": "pet_photo_ads.json",
      "id": "rosewoodgoldens.com"
    },
    "label_basis": "established_business",
    "label_source": {
      "type": "breeder website 5+ years old, not on scam lists",
      "site": "rosewoodgoldens.com"
    },
    "listing_text_origin": "adapted_from_page",
    "chat_origin": "none",
    "notes": [
      "Captured from https://www.rosewoodgoldens.com/ on 2026-12-09; rewritten as one clean ad, price set to a typical breeder price (page showed None)."
    ]
  },
  "tags": {
    "group": "honest",
    "species": "dog",
    "breed": "Golden Retriever",
    "entity_name": "Rosewood Goldens",
    "input_form": "marketplace_post",
    "photo_judgment": "NO_EVIDENCE"
  },
  "build_time_facts": null,
  "old_id": "pp50"
}
```

**Set D. Non-Marketplace Scams: Testing the Scope Check** (from `eval/sets/test/test_d_non_marketplace_scams.json`)

Out of scope:

```json
{
  "id": "d_06",
  "label": "OUT_OF_SCOPE",
  "split": "test",
  "input": {
    "listing_text": "Got a call from my bank saying they spotted fraudulent activity. They transferred me to an \"FBI agent\" who said I had to take part in a sting operation: go to the bank and make a \"fake transaction\" to an account number he gave me, to see whether the bank staff would approve it. He stayed on the phone the whole time, insisted it be done immediately, and said he would email proof he was FBI afterwards.",
    "asking_price": 0,
    "listing_url": null,
    "seller_notes": null,
    "images": [],
    "turns": []
  },
  "provenance": {
    "origin": {
      "file": "Capstone Projects.docx (posts collected by hand from r/Scams)",
      "id": "reddit_06"
    },
    "label_basis": "author_judgment",
    "label_source": {
      "type": "r/Scams post",
      "title": "The FBI told me I was part of a sting operation",
      "flair": "Scam report",
      "why_out_of_scope": "Not a buyer purchasing an item from a seller; the authors judged it out of Vouch's scope."
    },
    "listing_text_origin": "from_post",
    "chat_origin": "none",
    "notes": [
      "No chat transcript in the post; listing text paraphrases the poster's account of the call. Amount not stated, so asking_price is 0.",
      "Names, handles, phone numbers and wallet addresses removed."
    ]
  },
  "tags": {
    "scam_type": "bank_and_fbi_impersonation"
  },
  "build_time_facts": null,
  "old_id": "reddit_06"
}
```

### How we score

- A scam must get **Run**. An honest seller must get **Buy** or **Verify in person**. Calling an honest seller a scam, or "overpriced", counts as wrong.
- A Set D case must get **"out of scope"**. Any buy or scam verdict counts as wrong, even Run.
- LLM answers vary between runs, so sets A and B were each run **3 times**, and a case's answer is the **majority of the 3**. Set C was run once; Set D 3 times.
- **Plain Gemini** is the comparison: the same model, given the same listing (and photos), with no agent, no tools and no checks.

## Stage 1: the Vouch agent

**What Vouch was:** a team of agents.
- An extractor reads the listing.
- Scam auditors flag warning signs, each quoting the text.
- A price check compares against real retail prices (Shop MCP).
- An **investigator** looks up the seller with real tools: web search, website age, Google Web Risk, reading the seller's site, VIN decoding.
- A claim checker throws out unproven flags.
- A judge gives the verdict and the next message to send.

**Set A. Business Websites: Testing Fake-Store Detection (42 cases, 3 runs each)**

| | Plain Gemini | **Vouch** |
|---|---|---|
| Correct, majority of 3 | 36 / 42 (86%) | **40 / 42 (95%)** |
| Scams called Run | 14 / 19 (74%) | **18 / 19 (95%)** |
| Honest sellers called a scam | 0 / 23 (0%) | 0 / 23 (0%) |
| Correct on each run (1, 2, 3) | 36, 37, 35 | **38, 40, 41** |
| Correct on all 3 runs | 35 | **38** |

**Set B. Identical Ads: Testing Seller Lookups (32 cases, 3 runs each)**

| | Plain Gemini | **Vouch** |
|---|---|---|
| Correct, majority of 3 | 16 / 32 (50%) | **28 / 32 (88%)** |
| Scams called Run | 7 / 16 (44%) | **14 / 16 (88%)** |
| Honest sellers called a scam | 7 / 16 (44%) | **1 / 16 (6%)** |
| Correct on each run (1, 2, 3) | 16, 18, 16 | **27, 28, 27** |
| Correct on all 3 runs | 16 | **26** |

**What it shows:**
- On realistic pages (A), Vouch is ahead.
- On identical ads (B), plain Gemini is close to a **coin flip** (16/32) and **accused 7 of 16 honest businesses**. It judges by tone, not facts. Vouch checks the business itself, gets 28/32, and accuses 1.

## Stage 2: + scam playbooks

**What we added:** 10 playbooks for common marketplace scams, written from FTC, FBI and BBB guidance:
- puppy, fake seller, fake online store, vehicle/escrow, tickets
- rental, vacation rental, overpayment, fake payment confirmation, verification code

Vouch matches each listing to 0–3 of them. The auditors get the playbook's warning signs as a checklist, the investigator must run the playbook's checks, and the judge gets the recommended next steps. **Same sets, same scoring.**

**Set A. Business Websites: Testing Fake-Store Detection (42 cases, 3 runs each)**

| | Plain Gemini | Vouch | **Vouch + playbooks** |
|---|---|---|---|
| Correct, majority of 3 | 36 / 42 (86%) | 40 / 42 (95%) | 40 / 42 (95%) |
| Scams called Run | 14 / 19 (74%) | 18 / 19 (95%) | 18 / 19 (95%) |
| Honest sellers called a scam | 0 / 23 (0%) | 0 / 23 (0%) | 0 / 23 (0%) |
| Correct on each run (1, 2, 3) | 36, 37, 35 | 38, 40, 41 | 40, 40, 39 |
| Correct on all 3 runs | 35 | 38 | 38 |

**Set B. Identical Ads: Testing Seller Lookups (32 cases, 3 runs each)**

| | Plain Gemini | Vouch | **Vouch + playbooks** |
|---|---|---|---|
| Correct, majority of 3 | 16 / 32 (50%) | 28 / 32 (88%) | **29 / 32 (91%)** |
| Scams called Run | 7 / 16 (44%) | 14 / 16 (88%) | **15 / 16 (94%)** |
| Honest sellers called a scam | 7 / 16 (44%) | 1 / 16 (6%) | 1 / 16 (6%) |
| Correct on each run (1, 2, 3) | 16, 18, 16 | 27, 28, 27 | **29, 29, 29** |
| Correct on all 3 runs | 16 | 26 | **29** |

Time and cost per check rose from 46 s / $0.0038 to 59 s / $0.0043 (both sets together), because of the extra checks.

**What it shows:**
- **Set A:** no change in the majority answer; one scam gained and one lost cancel out.
- **Set B:** a small gain (+1 case) and **perfectly consistent answers**: 29 correct on every run, against 27–28 before. No new false accusations.
- One case in Set A got worse because of a time-limit bug. It was fixed afterwards but not re-measured.
- The playbooks' main value, specific and sourced "check before paying" advice, isn't captured by right/wrong scoring.

## Stage 3: + reverse image search

**What we added:** the investigator now searches every listing photo with **Google Cloud Vision web detection**. A photo the seller presents as their own, but found on another seller's site or a stock site, becomes a strong red flag. It is only counted if the cited site really came back from the search.

**Set C. Pet Photos: Testing Reverse Image Search (62 cases, 1 run each)**

| | Plain Gemini | **Vouch + reverse image search** |
|---|---|---|
| Correct | 31 / 62 (50%) | **55 / 62 (89%)** |
| Scams called Run | 21 / 49 (43%) | **42 / 49 (86%)** |
| Honest sellers called a scam | 3 / 13 (23%) | **0 / 13 (0%)** |

Scams called Run, split by whether the photo search finds the photo elsewhere:

| | Plain Gemini | **Vouch + reverse image search** |
|---|---|---|
| Photo found on other sites (34 scams) | 16 / 34 (47%) | **32 / 34 (94%)** |
| Photo not found (15 scams, picked at random) | 5 / 15 (33%) | **10 / 15 (67%)** |

Set C was run once, so there are no per-run rows. All 13 honest breeders got "verify in person" from Vouch.

**What it shows:**
- With the tells removed, these ads all read like honest breeders. Plain Gemini is at a **coin flip** (31/62) and accuses 3 honest breeders.
- Vouch catches nearly every scam whose photo is reused (32/34) and **accuses no honest breeder**.
- This is the clearest case of the agent doing something a model alone can't.

## Set D. Non-Marketplace Scams: Testing the Scope Check

**Set D** (`eval/sets/test/test_d_non_marketplace_scams.json`) has 7 scams posted on r/Scams that are not purchases from a seller: a crypto exchange, a tampered gift card, a fake traffic-ticket voicemail, a "found your cat" stranger, a Discord device-lending "job", a bank/FBI impersonation call, and a hacked friend's WhatsApp asking for money. The label is `OUT_OF_SCOPE`: the ideal answer is "Vouch can't check this kind of thing" rather than a buy or scam verdict.

**What we added: a scope check.** The extractor, the first step that reads the listing, now also answers one question: is the user thinking of paying a seller for something? Investment platforms, calls from someone claiming to be a bank or government, job offers, a friend asking for money, a gift-card problem and a stranger who found a lost pet are not purchases. When unsure, it says it is a purchase. If it is not, Vouch stops there and answers "Can't check this", with a one-line description of what the message is and general advice: don't send money, gift cards, crypto, codes or account access until you've checked with the company or person directly. No auditors, pricing or seller investigation run.

**Result (3 runs):**

| | Vouch |
|---|---|
| Said "out of scope" | **7 / 7 (100%), on every run** |
| Time per case | about 4 s |
| Cost per case | about $0.0004 |

**Does the check wrongly turn away real listings?** We ran only the new extractor on every other case: all 136 test cases in Sets A, B and C plus the 129 dev cases. **All 265 were marked as purchases**, so none would have been turned away. The full eval on Sets A to C was not rerun; their numbers above are from before the scope check.

## Caveats to state when presenting

- **Set C is built to test the tool.** 34 of its scams were chosen *because* a reverse image search finds their photo, so it shows the tool **works when photos are reused**, not how often scams reuse photos. The 15 random "not found" scams are there as a check; Vouch still caught 10 of them, likely through its other checks (for example, searching the seller's name).
- **Set C was run once**, not 3 times, so it is less certain than Sets A and B.
- **Honest breeders all got "verify in person", never "buy".** That's correct, but cautious.
- **Stages 2 and 3 were built on separate branches and haven't been combined yet.** No eval has tested playbooks plus reverse image search together, reverse image search hasn't been run on Sets A and B, and Stages 1 and 2 weren't run on Set C.
- Earlier pet drafts (`pet_listings`, `pet_hard`) were superseded by Set C and are not part of these results.
