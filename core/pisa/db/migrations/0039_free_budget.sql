-- v0.1.8: a budget for what costs nothing (Gemini Live on the free own-use tier): booked at €0, no caps.
ALTER TABLE llm_calls DROP CONSTRAINT llm_calls_budget_check;
ALTER TABLE llm_calls ADD CONSTRAINT llm_calls_budget_check CHECK (budget IN ('owner', 'eval', 'night', 'free'));
