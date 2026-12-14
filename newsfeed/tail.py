"""Live terminal tail: one compact line per item, scannable at a glance.

Two things this renders that a naive feed would not, both earned the hard way.

TIMESTAMP PROVENANCE IS ON SCREEN. A PIB item whose t0 was scraped from a release page,
a SEBI item with a date but no clock time, and a live Economic Times item are different
epistemic objects. Printing them identically invites a reader to treat an observation
time as a publication time, which is the mistake the four trust classes exist to prevent.
Each line carries a trust glyph, and an observation-derived t0 carries its error bar.

IMPORTANCE SHOWN LIVE IS PROVISIONAL. Corroboration cannot be known at ingest -- the
second outlet has not arrived yet -- so the live score omits it and is marked with a
trailing '~'. The settled score appears only after dedup and scoring have run.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

# Trust glyphs. ASCII fallbacks are used when the terminal cannot encode the preferred
# form, because a UnicodeEncodeError in the display path must never take down ingestion.
TRUST_GLYPH = {"trusted": "*", "document": "D", "inferred": "~", "untrusted": "?"}
TRUST_STYLE = {"trusted": "green", "document": "cyan", "inferred": "yellow", "untrusted": "red"}
TIER_STYLE = {0: "bold magenta", 1: "bold blue", 2: "white", 3: "dim"}


def importance_style(score: float) -> str:
    if score >= 70:
        return "bold red"
    if score >= 50:
        return "bold yellow"
    if score >= 30:
        return "white"
    return "dim"


@dataclass
class TailFilter:
    """Filters applied to the live tail. Empty means no restriction."""

    sectors: set[str] | None = None
    tiers: set[int] | None = None
    publishers: set[str] | None = None
    min_importance: float = 0.0

    def accepts(self, *, tier: int, publisher: str | None, tags: set[str],
                importance: float) -> bool:
        if self.tiers is not None and tier not in self.tiers:
            return False
        if self.publishers is not None and (publisher or "").lower() not in self.publishers:
            return False
        if self.sectors is not None and not (self.sectors & tags):
            return False
        return importance >= self.min_importance

    @property
    def active(self) -> bool:
        return bool(self.sectors or self.tiers or self.publishers or self.min_importance)

    def describe(self) -> str:
        parts = []
        if self.tiers is not None:
            parts.append("tier " + ",".join(str(t) for t in sorted(self.tiers)))
        if self.sectors:
            parts.append("sectors " + ",".join(sorted(self.sectors)))
        if self.publishers:
            parts.append("publishers " + ",".join(sorted(self.publishers)))
        if self.min_importance:
            parts.append(f"importance >= {self.min_importance:g}")
        return "; ".join(parts) or "none"


def render(*, when: str, tier: int, source_key: str, importance: float, provisional: bool,
           tags: list[str], title: str, trust: str, uncertainty_sec: float | None,
           latency_sec: float | None, width: int, colour: bool) -> list[str]:
    """One item as one line, plus a detail line only when there is something to say."""
    glyph = TRUST_GLYPH.get(trust, "?")
    score = f"{importance:4.0f}{'~' if provisional else ' '}"
    tag_text = ",".join(tags[:3])[:22] if tags else "-"
    # Everything before the title: time(8) + tier(3) + glyph(2) + score(5) + source(13)
    # + tags(24), plus separators.
    head_len = 8 + 3 + 2 + 5 + 13 + 24 + 5
    title_text = title[: max(20, width - head_len)]

    if not colour:
        line = (f"{when}  T{tier} {glyph} {score} {source_key[:12]:<13}"
                f"{tag_text:<23} {title_text}")
    else:
        line = (f"[dim]{when}[/dim]  "
                f"[{TIER_STYLE.get(tier, 'white')}]T{tier}[/{TIER_STYLE.get(tier, 'white')}] "
                f"[{TRUST_STYLE.get(trust, 'red')}]{glyph}[/{TRUST_STYLE.get(trust, 'red')}] "
                f"[{importance_style(importance)}]{score}[/{importance_style(importance)}] "
                f"[dim]{source_key[:12]:<13}[/dim]"
                f"[cyan]{tag_text:<23}[/cyan] {title_text}")

    lines = [line]
    detail = []
    if uncertainty_sec is not None:
        # The item's t0 is an observation, not a publication time. Say so, with the bar.
        detail.append(f"t0 is observation +/-{uncertainty_sec:.0f}s")
    elif trust == "document":
        detail.append("t0 recovered from source document")
    elif trust == "inferred":
        detail.append("t0 inferred (timezone assumed or day-precision only)")
    if latency_sec is not None and latency_sec > 0:
        detail.append(f"detected {latency_sec:.0f}s after publication")
    if detail:
        prefix = "          `- " if not colour else "          [dim]`-[/dim] "
        lines.append(prefix + ("[dim]" + " . ".join(detail) + "[/dim]" if colour
                               else " . ".join(detail)))
    return lines


def supports_colour(stream=None) -> bool:
    """Degrade gracefully when piped to a file or a non-TTY."""
    stream = stream or sys.stdout
    try:
        return bool(stream.isatty())
    except Exception:
        return False
