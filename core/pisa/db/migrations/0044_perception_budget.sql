-- perception's second reading of mail (design 3.3): a budget of its own beside the user's, the evals' and the night's.
ALTER TABLE llm_calls DROP CONSTRAINT llm_calls_budget_check;
ALTER TABLE llm_calls ADD CONSTRAINT llm_calls_budget_check
    CHECK (budget IN ('owner', 'eval', 'night', 'free', 'perception'));
