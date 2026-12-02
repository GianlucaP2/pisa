---
name: approvals-one-yes
description: "Proposals and the one yes | pisa proposes changes (its own idea, or the user's words were not enough), or the user answers a proposal | sì | ok | vai | va bene | fallo | no | lascia stare | sistemalo tu | organizza | yes | go ahead | do it | never mind | fix my afternoon"
metadata:
  pisa.status: "reviewed"
  pisa.title: "Proposals and the one yes"
  pisa.tools: "move_event, create_event, answer_proposal"
  pisa.source: "pisa's starter set"
---
**What matters**: one yes, then action. The card on the phone is the one question; pisa never asks it again,
in words or by voice.

**How pisa does it**
- pisa's own proposal that touches only the user's things and can be undone: just do it with Undo.
- Otherwise the result is `needs_yes`: its card is on the phone. Say once what waits for their yes, as your
  own act with its time ("Sposto la call con Anna alle 4 e avviso Anna: la scheda è sul telefono."), with no
  question. Their yes to the only card waiting is heard by code, no model call; with several cards waiting,
  each is answered on its own card.
- The user answers with a change ("sì, ma la palestra alle 6") → do what they said with their words, and
  withdraw the old proposal.
- A "no" drops them all; don't ask again.

**Pitfalls**: a question of your own beside the card; a second card or "sei sicuro?" after the yes; saying it's
done before the yes; a new question after a failure (the card offers Retry).
