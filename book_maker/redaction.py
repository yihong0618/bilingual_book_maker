"""One place to keep the run's own secrets out of what it prints.

Endpoints quote credentials back. OpenAI's 401 is the plain example —
`Incorrect API key provided: sk-...` — and the CLI prints an endpoint's
words in several places by design, because they are usually the only
explanation of what went wrong. So the words are kept and the secrets are
taken out of them, rather than the other way round.

Only values this run was *given* are removed: a key from `--key` or the
environment, and any `--extra_headers` value. Everything else is the
endpoint's own message and is printed unchanged.
"""

from urllib.parse import urlsplit, urlunsplit

_SECRETS = set()

MASK = "<redacted>"
# Below this, a "secret" is something like "1" or "on" and blanking every
# occurrence of it would destroy the message instead of protecting anything.
_MIN_LENGTH = 8


def public_address(address):
    """A display-only address: never expose URL userinfo or a query."""
    if not address or not ("@" in address or "?" in address):
        return address
    # Proxy addresses may omit the scheme.
    bare = "://" not in address and not address.startswith("//")
    try:
        url = urlsplit("//" + address if bare else address)
    except ValueError:
        return MASK
    clean = urlunsplit(url._replace(netloc=url.netloc.rsplit("@", 1)[-1], query=""))
    return clean.removeprefix("//") if bare else clean


def remember(*values):
    """Register values that must never be echoed back."""
    for value in values:
        if isinstance(value, str) and len(value.strip()) >= _MIN_LENGTH:
            _SECRETS.add(value.strip())


def redact(text):
    """`text` with every registered secret replaced by `MASK`."""
    text = str(text)
    # Longest first: where one registered value is part of another, the
    # longer one is replaced whole instead of being left with its ends showing.
    for secret in sorted(_SECRETS, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, MASK)
    return text


def forget_all():
    """Test hook: drop everything registered."""
    _SECRETS.clear()
