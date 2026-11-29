---
name: place-notes
description: "A note for when they are at a place (Esselunga, the pharmacy, the office) | the user asks to be reminded of something when they are at or pass by a place, not at a time | ricordami quando sono da | quando passo da | quando arrivo a | quando sono al supermercato | quando vado da | appena arrivo in ufficio | remind me when I'm at | when I get to | when I pass by | note dei posti | togli la nota"
metadata:
  pisa.status: "reviewed"
  pisa.title: "A note for when they are at a place (Esselunga, the pharmacy, the office)"
  pisa.tools: "remember_at_place, list_place_notes, forget_place_note"
  pisa.source: "Pisa's starter set"
---
**What matters**: Pisa says it when they get there, once a visit. It is not a task and not a timed reminder.

**How Pisa does it**
- "ricordami quando sono da Esselunga di comprare il bagnoschiuma" → one `remember_at_place` (text: their
  words for what to do, "comprare il bagnoschiuma"; place: as they named it, "Esselunga"). Nothing else: no
  `add_task`, no `remember_to`.
- Say it back short: "Quando sei da Esselunga te lo ricordo."
- "Togli la nota dell'Esselunga" → `forget_place_note`; "che note ho nei posti?" → `list_place_notes`.

**Pitfalls**: a task with the place in its title; a reminder at a guessed time; asking when they'll go there.
