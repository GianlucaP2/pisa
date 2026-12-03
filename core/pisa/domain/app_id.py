# SPDX-License-Identifier: AGPL-3.0-only
"""The iPhone app's App ID, `<team id>.<bundle id>`: what App Attest proves a phone's key against (contract
2.8, `PISA_APNS_TEAM_ID` + `PISA_APNS_TOPIC`). One reading of its shape, for `pisa init` (which writes the
two settings) and `pisa doctor` (which checks them)."""

import re

TEAM_ID_RE = re.compile(r"^[A-Z0-9]{10}$")  # Apple's team id: 10 capitals and digits
# A bundle id: at least two dot-separated labels of letters, digits and hyphens.
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")


def split(app_id: str) -> tuple[str, str]:
    """`A1B2C3D4E5.com.example.pisa` -> (`A1B2C3D4E5`, `com.example.pisa`): at the first dot. No dot: the
    whole text is the team part and the bundle id is empty."""
    team, _, topic = app_id.strip().partition(".")
    return team, topic


def is_team_id(team: str) -> bool:
    return TEAM_ID_RE.fullmatch(team) is not None


def is_bundle_id(topic: str) -> bool:
    return BUNDLE_ID_RE.fullmatch(topic) is not None
