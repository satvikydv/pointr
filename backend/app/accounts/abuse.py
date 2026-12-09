"""Keeping the free allowance to one per person.

Once requests run on Pointr's key, the API is a free model endpoint for
anyone who can make accounts. These checks make that slow and tedious, not
impossible:

  - new accounts need a verified email, and not one from a disposable-mail
    service;
  - one account per email: plus-aliases and Gmail's dots count as the same
    address, and an email already used with Google can't start a second
    account through GitHub (or the other way round);
  - at most `max_free_accounts_per_device` free accounts per device, using a
    hashed machine id the app sends when it finishes signing in;
  - a per-account rate limit on requests that run on Pointr's key, on top of
    the per-IP one.
"""
import time

from fastapi import HTTPException

from app.accounts import runtime
from app.config import settings

# Common disposable-mail services. Not complete (no list is); the cost of
# missing one is a single extra free allowance. `blocked_email_domains` in
# settings adds more without a release.
DISPOSABLE_DOMAINS = frozenset("""
10minutemail.com 10minutemail.net 1secmail.com 1secmail.net 1secmail.org 20minutemail.com
33mail.com burnermail.io discard.email dispostable.com emailfake.com emailondeck.com
fakeinbox.com getairmail.com getnada.com grr.la guerrillamail.biz guerrillamail.com
guerrillamail.de guerrillamail.info guerrillamail.net guerrillamail.org guerrillamailblock.com
inboxkitten.com mail.gw mail.tm mailcatch.com maildrop.cc mailinator.com mailinator.net
mailnesia.com mailsac.com mintemail.com mohmal.com moakt.com mytemp.email nada.email
pokemail.net sharklasers.com spam4.me spamgourmet.com temp-mail.io temp-mail.org tempail.com
tempmail.com tempmail.net tempmailo.com tempr.email throwawaymail.com tmail.ws tmpmail.net
tmpmail.org trashmail.com trashmail.de trashmail.net yopmail.com yopmail.fr yopmail.net
""".split())

GMAIL = {"gmail.com", "googlemail.com"}
PROVIDER_NAMES = {"google": "Google", "github": "GitHub"}


def email_key(email: str | None) -> str | None:
    """The address with aliases folded away: lower case, no "+tag", and for
    Gmail no dots and one domain. Two addresses with the same key reach the
    same inbox."""
    if not email or "@" not in email:
        return None
    local, _, domain = email.strip().lower().rpartition("@")
    local = local.split("+", 1)[0]
    if domain in GMAIL:
        local, domain = local.replace(".", ""), "gmail.com"
    if not local or not domain:
        return None
    return f"{local}@{domain}"


def is_disposable(email: str) -> bool:
    domain = email.strip().lower().rpartition("@")[2]
    blocked = DISPOSABLE_DOMAINS | {d.lower() for d in settings.blocked_email_domains}
    return any(domain == d or domain.endswith("." + d) for d in blocked)


def new_account_refusal(email: str | None) -> tuple[str, str] | None:
    """Why a new account can't be made with this email (a page title and
    text), or None when it can."""
    if not email:
        return ("Verified email needed",
                "Pointr needs a verified email on your Google or GitHub account. "
                "Add one there, then sign in again.")
    if is_disposable(email):
        return ("Email not accepted",
                "Disposable email addresses can't be used for a Pointr account. "
                "Sign in with an account that uses your regular email.")
    return None


def duplicate_email_message(other_provider: str) -> tuple[str, str]:
    name = PROVIDER_NAMES.get(other_provider, other_provider)
    return ("Account already exists",
            f"This email already has a Pointr account. Sign in with {name} instead.")


async def check_device(store, device_id: str, user: dict):
    """Links the device to the account, refusing a free account past the
    per-device cap. Accounts already linked to the device, and paid ones,
    always pass."""
    linked = await store.device_users(device_id)
    if user["id"] in linked:
        return
    if user.get("plan", "free") == "free" and len(linked) >= settings.max_free_accounts_per_device:
        raise HTTPException(status_code=403, detail={"error": "device_limit"})
    await store.link_device(device_id, user["id"])


async def user_rate_limit(user_id: str):
    """Fixed one-minute window per account, for requests on Pointr's key."""
    key = f"userrate:{user_id}:{int(time.time() // 60)}"
    r = runtime.redis()
    count = await r.incrby(key, 1)
    if count == 1:
        await r.expire(key, 65)
    if count > settings.user_rate_limit_per_minute:
        raise HTTPException(status_code=429, detail={"error": "rate_limited"})
