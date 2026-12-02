"""Credential-only masking for the assistant's view of an original bank message (owner decision 2026-12-02).

Unlike ``redaction.redact`` this removes nothing but security credentials, so the assistant can read the message as the
bank wrote it (names, merchants, amounts and dates stay). Masked:

* one-time codes, passwords, temporary keys and tokens (``[CODIGO]``), found with the same span finders as
  ``sensitive_codes`` / ``redaction`` but strictly: a warning sentence («No compartas este código con nadie: 482913»)
  does not exempt its code, and any letter-digit token of 6+ characters shortly after a label is a key;
* the 3-4 digit value next to a CVV / CVC / CVV2 / CID / «cód.» / CLV label (``[CODIGO]``);
* the secret part of URLs (token-like path segments, query and fragment values) (``[CODIGO]``);
* card numbers, contiguous or grouped 4-4-4-4 / 4-6-4 / 4-6-5 with spaces, NBSP, narrow NBSP, dots or dashes, and any
  other run of 9 or more digits, keeping only the last four (``[CUENTA-1234]``).

Amounts (``$1.234.567``, ``1.600.000,00``), dates and short references are left alone: a run that follows ``$``, ``.``,
``,`` or ``*``, or is glued to other characters, is not a card or account number.
"""
import re

from app.security.redaction import mask_url_secrets, redact_codes

_SEP = r"[ \u00a0\u202f.-]"
_NUMBER = re.compile(
    r"(?<![\w.,$*])(?:\d{4}(?:" + _SEP + r"\d{4}){2,3}|\d{4}" + _SEP + r"\d{6}" + _SEP + r"\d{4,5}|\d{9,})(?!\w|[.,]\d)"
)
_CVV = re.compile(
    r"(?i)(?<!\w)(?P<label>cv[vc]2?|cid|clv|c[oó]d\.)(?![^\W\d_])(?P<sep>[\s:=.#-]*(?:es\s+)?)(?P<value>\d{3,4})(?!\w|[.,]\d)"
)


def _keep_last4(match: re.Match) -> str:
    return "[CUENTA-" + re.sub(r"\D", "", match.group(0))[-4:] + "]"


def _mask_cvv(match: re.Match) -> str:
    return match.group("label") + match.group("sep") + "[CODIGO]"


def strip_credentials(text: str | None) -> str | None:
    """``text`` with credentials masked and everything else untouched; deterministic and idempotent."""
    if text is None:
        return None
    text = _CVV.sub(_mask_cvv, mask_url_secrets(text))
    return redact_codes(_NUMBER.sub(_keep_last4, text), strict=True)
