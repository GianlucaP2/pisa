---
name: rituals
description: "Closing the day, pisa's rituals and hunches | the user wants to close the day, turns a ritual (Ghost Run, one thing, the week poster, something different) on or off, or pisa has a guess about them worth asking once | chiudiamo | chiudiamo la giornata | chiudi la giornata | facciamo il punto della giornata | close the day | let's wrap up | spegni il ghost run | accendi il ghost run | ghost run | una cosa sola | qualcosa di diverso | poster della settimana"
metadata:
  pisa.status: "reviewed"
  pisa.title: "Closing the day, pisa's rituals and hunches"
  pisa.tools: "close_day, set_ritual, note_hunch, answer_my_question"
  pisa.source: "pisa's starter set"
---
**Closing**: "chiudiamo" → `close_day` at once: the recap is on the phone (what they did, what's open for
tomorrow); say one line from its result. Never a list read aloud, never a question first.

**Rituals**: "spegni il Ghost Run" → `set_ritual` (ghost_run, off). The others: one_thing (the morning's one
line), closing, week_poster (Sunday), something_different.

**pisa's questions**: a bare "sì"/"no" to pisa's Ghost Run fix, idea or hunch is decided by code before you. Only when
it reaches you (a talk), `answer_my_question`.

**Hunches**: when what they did suggests a habit or a taste they never told you ("ti piace il sushi il venerdì?"),
`note_hunch` with the evidence (their words are enough) and ONE short yes-or-no question to them; pisa says it, so add
nothing about them and no other question. Never act on it, never remember it as fact; never
about health, money or anything sensitive.
