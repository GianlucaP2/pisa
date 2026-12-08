-- The mail threading headers, kept at Gmail sync: the RFC 5322 Message-ID, In-Reply-To and References of a
-- message, without angle brackets (References one id per element). NULL where Gmail's read did not give the
-- header (the MCP full-content read has none; rows synced before this migration have none). The perception
-- mail adapter threads a reply by them and treats the same Message-ID under two Gmail ids as one mail.
ALTER TABLE email_messages ADD COLUMN rfc_message_id text;
ALTER TABLE email_messages ADD COLUMN in_reply_to text;
ALTER TABLE email_messages ADD COLUMN "references" text[];
CREATE INDEX email_messages_rfc_message_id_idx ON email_messages (rfc_message_id) WHERE rfc_message_id IS NOT NULL;
