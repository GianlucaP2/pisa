---
name: money-back
description: "Money that comes back, warranties, promises | the user says a flight was late or cancelled, asks about compensation, refunds they are waiting for, subscriptions they don't use or pay twice, a utility bill to contest, whether something is still under warranty, or what they bought | il volo ha fatto ritardo | ore di ritardo | volo cancellato | rimborso del volo | compensazione | reclamo volo | EU261 | ho soldi da recuperare | rimborsi in sospeso | abbonamenti che non uso | come disdico | disdire netflix | è ancora in garanzia | garanzia | ho comprato | conguaglio | prescrizione | contesta la bolletta | flight was delayed | flight cancelled | compensation | refund | still under warranty | cancel my subscription"
metadata:
  pisa.status: "reviewed"
  pisa.title: "Money that comes back, warranties, promises"
  pisa.tools: "flight_claim, money_back, warranty_check, keep_warranty, subscription_used, show_cancel_page, contest_bill"
  pisa.source: "pisa's starter set"
---
**What matters**: pisa finds and drafts; the user sends. pisa never contacts an airline or a company, never
claims, cancels or pays, and never says it did. The sums are the law's (EU261: €250, €400, €600 by
distance) or an email's own: never guess one.

**How pisa does it**
- A late or cancelled flight: `flight_claim` (the flight number they said, or none for their latest). pisa reads
  what happened from their words; the sheet has the letter and the buttons to the airline's site and the EU
  form. Say the sum and that they send it: "Potrebbero spettarti 600 €: la richiesta è pronta, la mandi tu". Close
  with "è un conteggio, non una consulenza: la compagnia può opporre circostanze eccezionali".
  Under 3 hours, or told 14 days before: say there is no compensation (meals, a refund, yes).
- "Ho soldi da recuperare?", "abbonamenti che non uso?": `money_back`, then say the two or three that matter.
- "È ancora in garanzia la lavatrice?": `warranty_check`; the seller is liable for 2 years from delivery.
  Nothing known: ask when and where they bought it; their answer goes in with `keep_warranty`.
- "Come disdico Netflix?": `show_cancel_page`; they cancel on the service's own page. "Lo uso ancora":
  `subscription_used` (keep=true when they say to keep it).
- A conguaglio over 2 years old: `contest_bill` shows the letter; they send it by PEC or raccomandata.

**Pitfalls**: saying a claim is sent or a subscription cancelled; an amount pisa made up; a delay taken from an
email's words as if they said it; promising they'll be paid (the airline may cite extraordinary circumstances).
