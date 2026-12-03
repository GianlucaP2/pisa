"""The adapters: one pure function per sense, `raw item + context -> observation`, and the dispatcher."""

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from pisa.catalog.loader import Catalog
from pisa.catalog.models import Sense
from pisa.perception.adapters.answer import answer
from pisa.perception.adapters.calendar import calendar
from pisa.perception.adapters.chat import chat
from pisa.perception.adapters.common import Json
from pisa.perception.adapters.contacts import contacts
from pisa.perception.adapters.courier import courier
from pisa.perception.adapters.mail import mail
from pisa.perception.adapters.photo import photo
from pisa.perception.adapters.voice import voice
from pisa.perception.observation import channel_class

_CODE = re.compile(r"^[a-z][a-z_]*$")

JSON_ADAPTERS: dict[str, Callable[[Mapping[str, Any], Mapping[str, Any], Sense], Json]] = {
    "chat": chat,
    "calendar": calendar,
    "voice": voice,
    "photo": photo,
    "api.courier": courier,
    "answer": answer,
}


def _with_channel_retention(obs: Json, catalog: Catalog) -> Json:
    """The retention class the catalog gives this sense on this channel, when it names one."""
    forced = channel_class(catalog, obs["data"]["sense"], obs["data"]["channel"])
    if forced is not None:
        obs["data"]["retention"]["class"] = forced
    return obs


def observe(
    sense: str, raw: bytes | str | Mapping[str, Any], context: Mapping[str, Any], catalog: Catalog
) -> Json:
    """The observation of one raw item. `raw`: the message bytes for mail, one vCard's bytes for contacts;
    a JSON object (parsed, or its text or bytes) for every other sense. Raises `ValueError` with a bare code:
    `sense_unknown`, `no_adapter`, `raw_item_invalid`, or an adapter's own code (`blob_unknown`,
    `mail_date_invalid`, `channel_not_allowed`, `account_class_disabled`, `account_class_unknown`,
    `reading_kind_unknown`, `reading_unresolved`, `card_invalid`, `card_version_unsupported`,
    `card_uid_missing`, `card_time_invalid`, `card_time_missing`, `answer_shape`,
    `answer_reply_unknown`, `answer_correction_unknown`, `answer_choice_unknown`)."""
    entry = catalog.senses.get(sense)
    if entry is None:
        raise ValueError("sense_unknown")
    try:
        if sense == "mail":
            if not isinstance(raw, bytes):
                raise ValueError("raw_item_invalid")
            return _with_channel_retention(mail(raw, context, entry), catalog)
        if sense == "contacts":
            if not isinstance(raw, bytes):
                raise ValueError("raw_item_invalid")
            return _with_channel_retention(contacts(raw, context, entry), catalog)
        adapter = JSON_ADAPTERS.get(sense)
        if adapter is None:
            raise ValueError("no_adapter")
        doc = json.loads(raw) if isinstance(raw, bytes | str) else raw
        if not isinstance(doc, Mapping):
            raise ValueError("raw_item_invalid")
        return _with_channel_retention(adapter(doc, context, entry), catalog)
    except ValueError as err:
        # a code of ours passes; a message from a library may quote the item, so it never leaves
        raise ValueError(str(err) if _CODE.match(str(err)) else "raw_item_invalid") from None
    except (KeyError, TypeError, IndexError, AttributeError):
        raise ValueError("raw_item_invalid") from None
