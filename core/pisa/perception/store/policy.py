"""The owner's signed settings the perception store reads (D-175 item 3).

**Key-match promotion** (`settings.perception.key_promotion`, `on` or `off`; absent: `off`). The product
keeps the user's settings as one JSON value (`app_settings['settings']`, `services.settings`), and any change
of this one is signed by the owner (device op `perception_key_promotion`, class `saved_approval`, as
`domain/signing.py` maps it, target the new value). The store only reads it, here, in the transaction that
replays: nothing is cached, so a change holds from the next replay, and a store with no settings table
(its own tests) reads `off`.

What it changes is the replay's alone (`store.replay`, step 6): with it on, a terminal step that moves no
money and that a record of a source the user connected states applies without the user's yes when a second
statement of the record's own key, from an anchored source, ties the record to the matter
(`replay.promotable`). Off, such a step is held and asked about, as V14 says. Nothing here writes or logs.
"""

import psycopg

KEY = "settings"
PATH = ("perception", "key_promotion")
ON, OFF = "on", "off"
VALUES = (OFF, ON)
DEFAULT = OFF
OP = "perception_key_promotion"  # the device op that signs any change of it; its target is the new value


def key_promotion(conn: psycopg.Connection) -> bool:
    """Whether the owner turned key-match promotion on (see the module docstring)."""
    there = conn.execute("SELECT to_regclass('public.app_settings') IS NOT NULL").fetchone()
    if there is None or not there[0]:
        return False
    row = conn.execute(
        "SELECT value #>> %s FROM public.app_settings WHERE key = %s", (list(PATH), KEY)
    ).fetchone()
    return row is not None and row[0] == ON


__all__ = ["DEFAULT", "KEY", "OFF", "ON", "OP", "PATH", "VALUES", "key_promotion"]
