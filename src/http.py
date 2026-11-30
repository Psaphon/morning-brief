"""Shared outbound HTTP client: an identifying User-Agent plus the operator's contact.

Every module builds its ``httpx.AsyncClient`` through :func:`make_client` so all requests
identify the tool the same way:

- ``User-Agent: MorningBrief/<version>``, plus `` (+<CONTACT_URL>)`` when a URL is set.
- ``From: <CONTACT_EMAIL>`` when an email is set. RFC 9110 section 10.1.2 defines ``From``
  for exactly this: the address of the person responsible for an automated client.

The email stays out of the User-Agent by default. Some sites' edges stall any request
whose User-Agent contains an email-shaped token: NPR timed out on every article page,
including with a made-up address, and answered at once when the same address moved to
``From`` (fix/npr-fetch-timeout, 2026-11-30). SEC EDGAR is the exception: its fair-access
policy asks for the address in the User-Agent, so the EDGAR client opts in with
``email_in_user_agent=True``.

With no contact set, the header is contact-less and one WARNING is logged per process.
The address itself is never logged.
"""

from __future__ import annotations

import logging
import tomllib
from importlib import metadata
from pathlib import Path

import httpx

from .config import contact_from_env

logger = logging.getLogger(__name__)

TOOL_NAME = "MorningBrief"
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"

_warned = False


def tool_version() -> str:
    """Installed package version; else pyproject.toml (the container copies it but does
    not install the package); else "0"."""
    try:
        return metadata.version("morning-brief")
    except metadata.PackageNotFoundError:
        pass
    try:
        return str(tomllib.loads(PYPROJECT.read_text())["project"]["version"])
    except (OSError, KeyError, ValueError):
        return "0"


def _warn_once_if_no_contact(contact_email: str, contact_url: str) -> None:
    global _warned
    if not (contact_email or contact_url) and not _warned:
        _warned = True
        logger.warning("CONTACT_EMAIL and CONTACT_URL are unset; sending a contact-less User-Agent")


def build_user_agent(
    contact_email: str = "", contact_url: str = "", email_in_user_agent: bool = False
) -> str:
    """Tool name and version, plus the contact URL; the email only when asked (EDGAR)."""
    email, url = contact_email.strip(), contact_url.strip()
    _warn_once_if_no_contact(email, url)
    base = f"{TOOL_NAME}/{tool_version()}"
    if email_in_user_agent and email:
        return f"{base} (contact: {email})"
    if url:
        return f"{base} (+{url})"
    return base


def build_headers(
    contact_email: str = "", contact_url: str = "", email_in_user_agent: bool = False
) -> dict[str, str]:
    """User-Agent, plus From carrying the email when one is set."""
    headers = {
        "User-Agent": build_user_agent(contact_email, contact_url, email_in_user_agent),
    }
    if contact_email.strip():
        headers["From"] = contact_email.strip()
    return headers


def make_client(
    contact_email: str | None = None,
    contact_url: str | None = None,
    email_in_user_agent: bool = False,
    **kwargs,
) -> httpx.AsyncClient:
    """The one place an AsyncClient is built. Contact defaults to the environment."""
    if contact_email is None and contact_url is None:
        contact_email, contact_url = contact_from_env()
    headers = {
        **kwargs.pop("headers", {}),
        **build_headers(contact_email or "", contact_url or "", email_in_user_agent),
    }
    kwargs.setdefault("follow_redirects", True)
    return httpx.AsyncClient(headers=headers, **kwargs)
