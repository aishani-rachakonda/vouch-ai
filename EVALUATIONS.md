# How I evaluated Vouch: datasets and results

## The datasets

I built and tuned Vouch on separate development sets, which are not reported here. Every result below comes from four test sets that were **frozen before the runs** and never used for tuning.

| Set | Cases | Scams | Honest | What each case is | What makes it a good test |
|---|---|---|---|---|---|
| **A. Business Websites: Testing Fake-Store Detection** (`test_a_business_websites`) | 42 | 19 | 23 | An item for sale on the website of a real, named business selling high-value goods (vehicles, trailers, boats, golf carts, shipping containers, farm equipment), as Vouch's link import captures it: the item's title, a short description and the link. No chat. | Realistic. Scams are businesses named in **BBB Scam Tracker victim reports**; honest sellers are BBB-accredited, long-established, or young but real businesses. |
| **B. Identical Ads: Testing Seller Lookups** (`test_b_identical_ads`) | 32 | 16 | 16 | A short template ad plus a 2-message chat naming a real business (trailers, vehicles, freight, parcel delivery, live animals). | Scam and honest ads use **word-for-word the same text**; only the business name differs. Reading can't separate them; only checking the business can. |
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

eval/results/   (the runs reported below)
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

Case ids: `a_s01…`/`a_h01…`, `b_s01…`/`b_h01…`, `c_s01…`/`c_h01…`, `d_01…` (s = scam, h = honest). For Sets A and B, plain Gemini keeps all 3 of its runs in one file (`__run1-3.json`). A few Vouch checks on Sets A and B crashed in the first run and were rerun; those files are marked `_rerun`.

### Examples

Each example is the test case as stored in the dataset file.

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
  }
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
  }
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
  }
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
  }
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
  "build_time_facts": null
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
  "build_time_facts": null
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
  "build_time_facts": null
}
```

### How I score

- Vouch and plain Gemini each give one of two answers: **Run** (likely a scam, don't pay) or **Looks Legit**.
- A scam must get **Run**, and an honest seller must get **Looks Legit**.
- A Set D case must get **"out of scope"**. Any Run or Looks Legit counts as wrong.
- **Plain Gemini** is the comparison: the same model (Gemini 4 Neon), given the same listing, price, chat and photos, with no agent, no tools and no checks, and the same two answers to choose from.

## Results

Vouch was evaluated on all four test sets. Both Vouch and plain Gemini use Gemini 4 Neon.

| Set | Plain Gemini | **Vouch** |
|---|---|---|
| A. Business Websites (42) | 40 / 42 (95%) | **42 / 42 (100%)** |
| B. Identical Ads (32) | 19 / 32 (59%) | **31 / 32 (97%)** |
| C. Pet Photos (62) | 29 / 62 (47%) | **60 / 62 (97%)** |
| D. Non-Marketplace Scams (7) | — | **7 / 7 (100%)**, all "out of scope" |

**How to read the metrics** (a scam is the positive class):

- **Precision:** when the system says Run, how often it really is a scam.
- **Recall:** the share of scams caught.
- **Specificity:** the share of honest sellers cleared.
- **F1:** balances precision and recall.
- **Balanced accuracy:** the average of recall and specificity, so a set with more scams than honest sellers (like C) doesn't flatter a system that calls everything a scam.
- **MCC** (Matthews correlation): from −1 to 1, where 0 is no better than chance.

### Set A. Business Websites: Testing Fake-Store Detection (42 cases: 19 scams, 23 honest)

| System | Correct | Scams Caught | Scams Missed | Honest Sellers Cleared | Honest Sellers Accused |
|---|---|---|---|---|---|
| **Vouch** | **42/42** | **19/19** | 0 | **23/23** | 0 |
| Plain Gemini | 40/42 | 17/19 | 2 | 23/23 | 0 |

| System | F1 | Precision | Recall | Specificity | Accuracy | Balanced Accuracy | MCC |
|---|---|---|---|---|---|---|---|
| **Vouch** | **1.00** | 1.00 | 1.00 | 1.00 | 100% | 100% | 1.00 |
| Plain Gemini | 0.94 | 1.00 | 0.89 | 1.00 | 95% | 95% | 0.91 |

**What it shows:** plain Gemini did well here (40/42), almost as well as Vouch (42/42). The fake stores are businesses named in public BBB scam reports, so plain Gemini has probably seen reports about many of them in its training data. It also sees the store's link, so it may recognize the store's name or web address. But it can't open the link or check anything. Vouch didn't have to rely on memory: it visited each site, looked each business up and got every case right.

### Set B. Identical Ads: Testing Seller Lookups (32 cases: 16 scams, 16 honest)

| System | Correct | Scams Caught | Scams Missed | Honest Sellers Cleared | Honest Sellers Accused |
|---|---|---|---|---|---|
| **Vouch** | **31/32** | **16/16** | 0 | **15/16** | 1 |
| Plain Gemini | 19/32 | 9/16 | 7 | 10/16 | 6 |

| System | F1 | Precision | Recall | Specificity | Accuracy | Balanced Accuracy | MCC |
|---|---|---|---|---|---|---|---|
| **Vouch** | **0.97** | 0.94 | 1.00 | 0.94 | 97% | 97% | 0.94 |
| Plain Gemini | 0.58 | 0.60 | 0.56 | 0.62 | 59% | 59% | 0.19 |

**What it shows:** the scam and honest ads are word-for-word the same; only the business name differs. Plain Gemini can only judge the text, so it is close to a coin flip (19/32) and accused 6 of 16 honest businesses. Vouch checks the named business itself and got 31/32, with 1 honest business accused.

### Set C. Pet Photos: Testing Reverse Image Search (62 cases: 49 scams, 13 honest)

| System | Correct | Scams Caught | Scams Missed | Honest Sellers Cleared | Honest Sellers Accused |
|---|---|---|---|---|---|
| **Vouch** | **60/62** | **48/49** | 1 | **12/13** | 1 |
| Plain Gemini | 29/62 | 20/49 | 29 | 9/13 | 4 |

| System | F1 | Precision | Recall | Specificity | Accuracy | Balanced Accuracy | MCC |
|---|---|---|---|---|---|---|---|
| **Vouch** | **0.98** | 0.98 | 0.98 | 0.92 | 97% | 95% | 0.90 |
| Plain Gemini | 0.55 | 0.83 | 0.41 | 0.69 | 47% | 55% | 0.08 |

Split by whether the photo search finds the photo elsewhere:

| | Plain Gemini | **Vouch** |
|---|---|---|
| Photo found on other sites (34 scams) | 14 / 34 | **34 / 34** |
| Photo not found (15 scams, picked at random) | 6 / 15 | **14 / 15** |
| Honest breeders cleared (13) | 9 / 13 | **12 / 13** |

**What it shows:** these ads have every obvious tell removed, so they all read like honest breeders. Plain Gemini got 29/62, missed 29 of the 49 scams and accused 4 honest breeders. Vouch got 60/62: reverse image search caught **all 34** scams whose photo was taken from another site, and it also caught 14 of the 15 whose photo hadn't been found when the set was built. This is the clearest case of the agent doing something a model alone can't.

### Set D. Non-Marketplace Scams: Testing the Scope Check (7 cases)

| System | Said "Out of Scope" |
|---|---|
| **Vouch** | **7/7** |

**What it shows:** Vouch doesn't give purchase advice on things it wasn't built to check. To make sure the scope check doesn't turn away real listings, I also ran it on all 136 cases in Sets A, B and C: **every one was marked as a purchase**.

### Overall

Plain Gemini does well when the page itself, or what it already knows, gives the scam away. When the ad looks normal and only a lookup can tell, it falls to about a coin flip. Vouch stays at 97% or better on every set because it checks the business, the website and the photos instead of judging by tone.

**Time and cost:** a Vouch check took about a minute (median 61 s on Set C) and about 30,000 tokens, mostly input. A plain Gemini answer took a few seconds and about 1,900 tokens. A Set D case stops at the scope check: about 4 s and 2,800 tokens.

## Caveats to state when presenting

- **Set C is built to test the tool.** 34 of its scams were chosen *because* a reverse image search finds their photo, so it shows the tool **works when photos are reused**, not how often scams reuse photos. The 15 random "not found" scams are there as a check; Vouch still caught 14 of them. For about half of those, the photo search did find a match in this run; for the rest, its other checks (for example, searching the seller's name) caught them.
- **Vouch was run once per set**, and plain Gemini once on Set C, so those numbers are less certain than a majority over several runs.
