-- Round 4 of v0.1.7: a matter exists from its first sign, and doubt lives on it as pending evidence.
-- A storyline's standing: `provisional` while its opening rests on the model's own doubt (or on an event whose
-- playbook's own opening was never seen) and nothing independent has corroborated it: its actions are proposals,
-- it closes nothing and moves no money. `confirmed` otherwise. Written by the replay, which derives it from the
-- storyline's events: it is never evidence of its own.
ALTER TABLE storyline
    ADD COLUMN standing text NOT NULL DEFAULT 'confirmed' CHECK (standing IN ('provisional', 'confirmed'));

-- Evidence that is on a storyline and waits there (it is not replayed): the code of the reason it waits with.
-- NULL when it replays, or is shown on the card as a proposal (`shown`). The Forse lane is the view of the
-- pending evidence that asks the user.
ALTER TABLE storyline_event
    ADD COLUMN pending text CHECK (pending IS NULL OR pending ~ '^[a-z][a-z0-9_]{1,63}$');
