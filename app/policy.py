"""Vouch's scam policy, shared by the listing auditor and the conversation auditor.

Rules for editing this file (they keep the evals honest):
- Describe behaviors as categories by what they do to the buyer. Do not quote example
  phrases, and do not name specific apps, companies, or products. The model already
  knows how these patterns are worded in the wild; what it cannot guess is OUR policy:
  which behaviors block a deal (HARD), which only warn (SOFT), and what is not a signal.
- Never add wording copied from an eval case. If an eval case fails, fix the category
  definition, then re-check on a set the prompt has not seen.
"""

SCAM_POLICY = """SCAM POLICY

The test behind every rule: does this take away the buyer's ability to inspect the item in person before paying, or to get their money back if something goes wrong?

HARD signals (block the deal) - the seller does, asks for, requires, or steers toward:
H1. Advance payment: any money before the buyer has inspected the item in person - a deposit, hold or reservation fee, partial or full payment - through any payment channel.
H2. Unprotected payment: payment methods or modes that remove buyer protection or cannot be reversed (prepaid or gift cards, cryptocurrency, wire or bank transfers, personal-transfer modes of payment apps), or a discount for using them.
H3. Third-party custody: the item or the money is held by someone other than the seller - a shipping, storage, escrow, transport or consignment company, an agent, or a relative - so the buyer cannot meet the seller and inspect it.
H4. Fees after commitment: new charges that appear in order to release, insure, transport, or deliver the item.
H5. Off-platform payment or data capture: sending the buyer to an outside website, store, link or form to order or pay, or asking for verification codes, account logins, or the buyer's financial or identity details.
H6. Inspection refused under pressure: refusing in-person viewing, testing, proof of ownership, or a reasonable photo request, while pushing the buyer to pay.
H7. Admitted imitation: wording that signals the item is a replica or imitation of a brand.
H8. Bait price: the listed price is openly not the real price.

SOFT signals (caution, not proof) - present, but no HARD behavior yet:
S1. Absent-seller story: the seller is away, deceased, deployed, relocated, or selling on someone else's behalf.
S2. Pressure: urgency, claimed competing buyers, or deadlines.
S3. Remote-only offer: shipping or delivery is the only option for an item normally sold locally, with no payment request yet.
S4. Channel switch: moving the conversation off the marketplace with no payment request yet.
S5. Weak seller profile: brand-new or unrated account, or only stock or borrowed photos.
S6. Over-assurance: unprompted insistence that the item or the seller is legitimate.
S7. Inconsistency or evasion: details that contradict the listing or earlier messages, or questions dodged.
S8. Too good to be true: an in-demand, recent item priced far below what it normally sells for, or complex electronics sold untested or as-is.

NOT signals - never flag these:
- Short, casual, or misspelled writing; missing box, receipt, or accessories (put follow-up checks in missing_info_questions instead).
- A seller refusing, denying, or warning against any behavior above.
- Mentions of someone else's past behavior, or hypotheticals.
- Shipping or payment handled through the marketplace's own checkout with its buyer protection.
- Normal requests to confirm a meeting time or place.

Severity: a HARD category is HARD only when the seller actually does or asks for it. If you are unsure whether it is really being asked for, use SOFT."""
