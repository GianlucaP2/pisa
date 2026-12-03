# Bundled third-party data (perception)

Data files read by code, bundled unchanged. Each one's licence is beside it. Neither is code, and neither is
ever edited here: a newer version replaces the file whole, with this table and the tests that pin it.

| File | What | Version (pinned) | Source | Licence (file beside it) | Read by |
|---|---|---|---|---|---|
| `public_suffix_list.dat` | The Public Suffix List, both sections (ICANN and private domains) | `VERSION: 2026-12-01_05-58-15_UTC`, `COMMIT: 72bb6bca9c33c4e9f153402f7a0319d8a4fbc7a5` (the list's own header); SHA-256 `09e139adc30c39a0427b38b8574749bb7a9dcbfc8dd7cb0b5ce3c4d123ae3d47` | https://publicsuffix.org/list/public_suffix_list.dat (the list's header asks to fetch it from there only) | Mozilla Public License 2.0, `LICENSE-MPL-2.0.txt` (the repository's `LICENSE`, https://github.com/publicsuffix/list); the file carries the MPL's Exhibit A notice and no Exhibit B notice, so MPL 2.0 section 3.3 lets it be part of this AGPL-3.0 work, as a separate, unmodified file | `pisa/perception/domains.py` (the organizational domain of RFC 7489 3.2) |
| `confusables.txt` | Unicode's confusable mappings for UTS #39 (Unicode Security Mechanisms) | `Version: 18.0.0`, `Date: 2026-08-06, 01:05:35 GMT` (the file's own header); SHA-256 `6ed3ee967c9dfdf6677d563c9985182fbc50a2efb7d6059cd57b2e2ce18f5b92` | https://www.unicode.org/Public/security/latest/confusables.txt (at its 18.0.0 release) | Unicode License v3, `LICENSE-Unicode-v3.txt` (https://www.unicode.org/license.txt); its copyright and permission notice travels with the file | `pisa/perception/confusable.py` (the skeleton of UTS #39 section 4) |

To update one: fetch the file from its source, read its licence again, replace the file, and change its
version and SHA-256 here; `tests/test_perception_confusable.py` checks both against the file.
