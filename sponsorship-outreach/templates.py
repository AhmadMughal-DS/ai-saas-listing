"""Email copy. Plain-text only, 1–2 links, no images/attachments in cold emails —
this is what keeps Email #1 in the primary inbox.

2026-11-29: the pitch is a homepage sponsorship. Every tool we email is already listed
on ToolverAI; the email offers to show it on the toolverai.com front page (marked
"Featured", as the editorial policy requires) in exchange for a sponsorship. The old
"send us your affiliate link" ask is gone. No traffic claims we cannot back up.
"""
from __future__ import annotations

from config import SPONSOR_TIERS, Settings
from sheet import ToolRow


def _footer(s: Settings) -> str:
    lines = [
        "—",
        "Not the right person? A quick pointer to whoever handles marketing or partnerships would be much appreciated.",
        "Prefer not to hear from us? Reply \"unsubscribe\" and we won't email you again.",
    ]
    if s.postal_address:
        lines.append(s.postal_address)
    return "\n".join(lines)


def _signature(s: Settings, include_site: bool = True) -> str:
    sig = f"Best,\n{s.sender_name}\nPartnerships · ToolverAI"
    return sig + (f"\n{s.website_url}" if include_site else "")


def _hello(tool: ToolRow, greeting_name: str) -> str:
    return f"Hi {greeting_name}," if greeting_name else f"Hi {tool.name} team,"


def initial_email(tool: ToolRow, s: Settings, video_url: str = "", correction: bool = False,
                  greeting_name: str = "") -> tuple[str, str]:
    """correction=True is the one-time re-pitch to companies whose first email carried a
    listing link that did not work: it says so plainly before the normal pitch.
    greeting_name: the owner's first name when the finder matched the address to a person."""
    subject = f"Feature {tool.name} on the ToolverAI homepage?"
    category = f" in our {tool.category} category" if tool.category else ""
    sorry = ("I wrote to you a while ago about your listing, but the link in that email did not work. "
             "Sorry about that — the working one is below.\n\n") if correction else ""
    video_line = f"We also made a short video about {tool.name}: {video_url}\n\n" if video_url else ""

    body = (
        f"{_hello(tool, greeting_name)}\n\n"
        f"{sorry}"
        f"I run ToolverAI, a directory where people find and compare AI tools. {tool.name} is already "
        f"listed{category}:\n"
        f"{tool.live_page}\n\n"
        f"If you'd like {tool.name} to be shown on the toolverai.com front page, you can sponsor us and we "
        f"will display {tool.name} on the homepage, marked as Featured, for as long as the sponsorship runs.\n\n"
        f"{video_line}"
        f"Interested? Reply to this email and I'll send you the options and prices. Your current listing "
        f"stays free either way.\n\n"
        # Keep total links ≤ 2: drop the site URL from the signature when a video link is present
        f"{_signature(s, include_site=not video_url)}\n\n"
        f"{_footer(s)}\n"
    )
    return subject, body


def followup_email(tool: ToolRow, s: Settings, original_subject: str, greeting_name: str = "") -> tuple[str, str]:
    subject = original_subject if original_subject.lower().startswith("re:") else f"Re: {original_subject}"
    body = (
        f"{_hello(tool, greeting_name)}\n\n"
        f"A short follow-up on my note about featuring {tool.name} on the ToolverAI homepage. "
        f"Your listing is here:\n"
        f"{tool.live_page}\n\n"
        f"If a sponsored front-page spot is of interest, a one-line reply is enough and I'll send the details.\n\n"
        f"If this isn't for you, no reply needed — I won't write again.\n\n"
        f"{_signature(s, include_site=False)}\n\n"
        f"{_footer(s)}\n"
    )
    return subject, body


def hot_lead_reply(tool_name: str, live_page: str, s: Settings, original_subject: str,
                   greeting_name: str = "") -> tuple[str, str]:
    """Reply to a positive response: the sponsorship options, homepage first. Plain text."""
    subject = original_subject if original_subject.lower().startswith("re:") else f"Re: {original_subject}"
    hi = f"Hi {greeting_name}," if greeting_name else f"Hi {tool_name} team,"
    tiers = "\n".join(
        f"  {i}. {t.name} · {t.price}\n     {t.includes}" for i, t in enumerate(SPONSOR_TIERS, 1)
    )
    body = (
        f"{hi}\n\n"
        f"Thanks for getting back to me!\n\n"
        f"These are the ways to sponsor ToolverAI and have {tool_name} featured:\n\n"
        f"{tiers}\n\n"
        f"Sponsored placements are marked as Featured on the site, and you can stop at the end of any month.\n\n"
        f"ToolverAI is a young directory, so I'd rather be straight with you: I'm happy to share our current "
        f"visitor numbers before you decide anything.\n\n"
        f"Everything builds on your existing listing ({live_page}). If any detail there needs correcting, "
        f"tell me and I'll update it.\n\n"
        f"{_signature(s)}\n"
    )
    return subject, body
