-- The intake's category was a second copy of what the item's events say (`playbooks.mail_category`): the
-- readers now take it from `item_event`. No index covered it.
ALTER TABLE email_messages DROP COLUMN intake_category;
