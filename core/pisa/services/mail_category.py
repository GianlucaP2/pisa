"""A mail's coarse category, read from its events: what the quiet inbox, a task's reason and the rules' "never
this kind" group mail by. It is never stored: the item's events say it (`domain.playbooks.mail_category`)."""

from collections.abc import Sequence
from typing import LiteralString

from pisa.domain.playbooks import mail_category


# SQL: the event kinds of the mail `email_messages <alias>`, as an array (empty when it has no event)
def kinds_sql(alias: LiteralString) -> LiteralString:
    return (
        "(SELECT coalesce(array_agg(e.kind), ARRAY[]::text[]) FROM item_event e "  # noqa: S608
        "JOIN source_item k ON k.id = e.item_id "
        f"WHERE k.source = 'mail' AND k.source_ref = {alias}.id)"
    )


def category_of(
    kinds: Sequence[str], address: str | None = None, blocked: frozenset[str] = frozenset()
) -> str:
    """The category a mail has: its events' (`mail_category`); a mail with none from a sender the user said
    never to read is `rule_sender`, any other is `info`."""
    if not kinds and address and address.strip().lower() in blocked:
        return "rule_sender"
    return mail_category(kinds)
