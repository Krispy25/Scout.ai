"""Small text helpers: HTML to plain text, tokenizing."""

from __future__ import annotations

import html
import re

_TAG = re.compile(r"<[^>]+>")
_BLOCK_END = re.compile(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</div>|</ul>|</ol>")
_LI = re.compile(r"(?i)<li[^>]*>")
_WORD = re.compile(r"[a-z0-9][a-z0-9+#]*")

STOPWORDS = frozenset(
    """a about above after again against all also am an and any are as at be because been
    before being below between both but by can could did do does doing down during each
    etc few for from further get had has have having he her here hers him his how i if in
    into is it its itself just let like make may me more most must my no nor not now of
    off on once only or other our ours out over own per same she should so some such than
    that the their theirs them then there these they this those through to too under until
    up us use using very via was we well were what when where which while who whom why
    will with within work working would you your yours team teams role company join
    including experience ability strong skills new across help years year plus""".split()
)


def html_to_text(s: str | None) -> str:
    """Turn job-board HTML (possibly HTML-escaped, like Greenhouse's) into plain text."""
    if not s:
        return ""
    s = html.unescape(s)  # Greenhouse sends escaped HTML: &lt;p&gt;...
    s = _LI.sub("\n- ", s)
    s = _BLOCK_END.sub("\n", s)
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def tokens(text: str) -> list[str]:
    """Lowercase word tokens without stopwords or bare numbers."""
    return [
        t
        for t in _WORD.findall(text.lower())
        if t not in STOPWORDS and not t.isdigit() and len(t) > 1
    ]
