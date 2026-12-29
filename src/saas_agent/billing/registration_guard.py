"""Registration anti-abuse helpers: email canonicalization, disposable domains, Turnstile."""

from __future__ import annotations

from typing import Optional

import httpx

from saas_agent.domain.exceptions import AuthenticationError, DomainError

# Common disposable / throwaway email domains.
# Intentionally excludes real mail providers and RFC example domains (example.com, example.org).
DISPOSABLE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "10minutemail.com",
        "10minutemail.net",
        "10minutemail.org",
        "10minmail.com",
        "20minutemail.com",
        "anonbox.net",
        "burnermail.io",
        "byom.de",
        "crazymailing.com",
        "deadaddress.com",
        "discard.email",
        "discardmail.com",
        "discardmail.de",
        "disposable.com",
        "disposableaddress.com",
        "disposableemailaddresses.com",
        "dispostable.com",
        "dodgit.com",
        "dropmail.me",
        "e4ward.com",
        "emailondeck.com",
        "emailtemporanea.com",
        "emailtemporario.com.br",
        "fakeinbox.com",
        "fakemailgenerator.com",
        "filzmail.com",
        "getairmail.com",
        "getnada.com",
        "grr.la",
        "guerrillamail.biz",
        "guerrillamail.com",
        "guerrillamail.de",
        "guerrillamail.info",
        "guerrillamail.net",
        "guerrillamail.org",
        "guerrillamailblock.com",
        "harakirimail.com",
        "inboxalias.com",
        "inboxbear.com",
        "incognitomail.org",
        "instantemailaddress.com",
        "jetable.org",
        "kasmail.com",
        "koszmail.pl",
        "mail-temporaire.fr",
        "mailcatch.com",
        "maildrop.cc",
        "mailexpire.com",
        "mailforspam.com",
        "mailinator.com",
        "mailinator.net",
        "mailinator.org",
        "mailinator2.com",
        "mailmetrash.com",
        "mailmoat.com",
        "mailnesia.com",
        "mailnull.com",
        "mailsac.com",
        "mailscrap.com",
        "mailtemp.info",
        "mailtothis.com",
        "mintemail.com",
        "moakt.com",
        "mohmal.com",
        "mytemp.email",
        "nada.email",
        "nada.ltd",
        "nospamfor.us",
        "nowmymail.com",
        "owlymail.com",
        "pokemail.net",
        "putthisinyourinbox.com",
        "sharklasers.com",
        "shitmail.me",
        "spam4.me",
        "spambox.us",
        "spamgourmet.com",
        "spamherelots.com",
        "spaml.com",
        "temp-mail.io",
        "temp-mail.org",
        "temp-mail.ru",
        "tempail.com",
        "tempemail.net",
        "tempinbox.com",
        "tempmail.com",
        "tempmail.de",
        "tempmail.net",
        "tempmail.plus",
        "tempmailaddress.com",
        "tempmailo.com",
        "tempr.email",
        "throwaway.email",
        "throwawaymail.com",
        "tmpmail.net",
        "tmpmail.org",
        "trash-mail.com",
        "trashmail.com",
        "trashmail.de",
        "trashmail.net",
        "trashmail.org",
        "wegwerfmail.de",
        "yopmail.com",
        "yopmail.fr",
        "yopmail.net",
    }
)


def canonicalize_email(email: str) -> str:
    """Normalize an email for trial-abuse deduplication (strip +tag and Gmail dots)."""
    norm = email.strip().lower()
    if "@" not in norm:
        return norm
    local, domain = norm.rsplit("@", 1)
    if "+" in local:
        local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def _is_disposable_domain(domain: str) -> bool:
    d = domain.strip().lower().rstrip(".")
    if not d:
        return False
    if d in DISPOSABLE_EMAIL_DOMAINS:
        return True
    parts = d.split(".")
    for i in range(1, len(parts) - 1):
        suffix = ".".join(parts[i:])
        if suffix in DISPOSABLE_EMAIL_DOMAINS:
            return True
    return False


def validate_registration_email(
    email: str, *, block_disposable: bool = True
) -> tuple[str, str]:
    """Validate syntax and optionally block disposable domains.

    Returns `(normalized_email, canonical_email)`.
    """
    norm = email.strip().lower()
    if "@" not in norm or norm.startswith("@") or norm.endswith("@"):
        raise DomainError("Invalid email address format", code="INVALID_EMAIL")
    local, domain = norm.rsplit("@", 1)
    if not local or not domain or "." not in domain:
        raise DomainError("Invalid email address format", code="INVALID_EMAIL")
    if block_disposable and _is_disposable_domain(domain):
        raise DomainError(
            "Disposable/temporary email addresses are not permitted",
            code="DISPOSABLE_EMAIL_NOT_ALLOWED",
        )
    return norm, canonicalize_email(norm)


async def verify_turnstile_token(
    token: Optional[str],
    *,
    secret_key: str,
    remote_ip: Optional[str] = None,
) -> None:
    """Verify a Cloudflare Turnstile token when `turnstile_secret_key` is configured."""
    cleaned = (token or "").strip()
    if not cleaned:
        raise DomainError(
            "Human verification (Turnstile) token is required",
            code="TURNSTILE_REQUIRED",
        )
    form: dict[str, str] = {
        "secret": secret_key,
        "response": cleaned,
    }
    if remote_ip:
        form["remoteip"] = remote_ip
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data=form,
            )
            data = resp.json() if resp.status_code == 200 else {}
    except Exception as exc:
        raise AuthenticationError(
            "Human verification service is temporarily unavailable; please retry"
        ) from exc
    if not data.get("success"):
        raise AuthenticationError("Human verification failed; please retry")
