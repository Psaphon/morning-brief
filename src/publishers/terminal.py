"""Rich terminal dashboard publisher.

Renders a quick summary of today's briefing in the terminal
using Rich tables and panels.
"""

from __future__ import annotations

import logging
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ..processors.lanes import section_titles as load_section_titles
from .html import art_block, dates_ahead_view, stack_view

logger = logging.getLogger(__name__)


def _change_color(pct: float | None) -> str:
    """Return color name for a percent change value."""
    if pct is None:
        return "dim"
    return "green" if pct >= 0 else "red"


def _format_change(pct: float | None) -> str:
    """Format a percent change value."""
    if pct is None:
        return "—"
    return f"{pct:+.2f}%"


def render_terminal(
    articles: list[dict[str, Any]],
    market_data: list[dict[str, Any]],
    health_checks: list[dict[str, Any]],
    art: dict[str, Any] | None = None,
    briefing: str | None = None,
    max_articles_per_category: int = 5,
    section_titles: dict[str, str] | None = None,
    dates_ahead: list[dict[str, Any]] | None = None,
    stack: list[dict[str, Any]] | None = None,
) -> None:
    """Render the briefing to the terminal using Rich.

    *section_titles* (section name -> reader title) title the category panels; None
    loads them from ``config/sections.toml``. Articles keep the name as their category.
    *dates_ahead* entries are listed after the sections, then the *stack* release lines;
    none hides each panel.
    """
    if section_titles is None:
        section_titles = load_section_titles()
    console = Console()
    console.print()

    # Header
    console.rule("[bold blue]Morning Brief[/bold blue]")
    console.print()

    # Daily briefing narrative
    if briefing:
        console.print(Panel(briefing, title="[bold]Today's Briefing[/bold]", border_style="yellow"))
        console.print()

    # Art of the day (same block as the page; museum text is escaped for Rich)
    block = art_block(art)
    if block:
        lines = []
        if block["theme"]:
            lines.append(f"[italic]{escape(block['theme'])}[/italic]")
            lines.append("")
        lines.append(f"[bold]{escape(block['title'])}[/bold]")
        byline = ", ".join(x for x in (block["artist"], block["date"]) if x)
        if byline:
            lines.append(f"  {escape(byline)}")
        if block["medium"]:
            lines.append(f"  [dim]{escape(block['medium'])}[/dim]")
        if block["note"]:
            lines.append("")
            lines.append(escape(block["note"]))
        credit = " ".join(x for x in (block["credit"], block["url"]) if x)
        if credit:
            lines.append(f"  [dim]{escape(credit)}[/dim]")
        console.print(
            Panel("\n".join(lines), title="[bold]Art of the day[/bold]", border_style="magenta")
        )
        console.print()

    # Market overview
    if market_data:
        market_table = Table(title="Markets", show_header=True, header_style="bold")
        market_table.add_column("Symbol", style="bold")
        market_table.add_column("Value", justify="right")
        market_table.add_column("Change", justify="right")

        for item in market_data:
            symbol = item["symbol"]
            value = item.get("value")
            change_pct = item.get("change_pct")

            # Format value
            if value is None:
                val_str = "—"
            elif value >= 1_000_000_000:
                val_str = f"${value / 1e9:.1f}B"
            elif value >= 1000:
                val_str = f"${value:,.0f}"
            elif value >= 1:
                val_str = f"${value:,.2f}"
            else:
                val_str = f"{value:,.2f}"

            color = _change_color(change_pct)
            change_str = _format_change(change_pct)

            market_table.add_row(symbol, val_str, Text(change_str, style=color))

        console.print(market_table)
        console.print()

    # Articles by category
    categories: dict[str, list] = {}
    for article in articles:
        cat = article.get("category", "Other")
        categories.setdefault(cat, []).append(article)

    for category, cat_articles in categories.items():
        lines = []
        for article in cat_articles[:max_articles_per_category]:
            source = article.get("source", "?")
            title = article.get("title", "Untitled")
            summary = article.get("summary", "")

            lines.append(f"[bold]{title}[/bold]")
            lines.append(f"  [dim]{source}[/dim]")
            if summary:
                # Truncate long summaries for terminal
                if len(summary) > 200:
                    summary = summary[:197] + "..."
                lines.append(f"  {summary}")
            lines.append("")

        remaining = len(cat_articles) - max_articles_per_category
        if remaining > 0:
            lines.append(f"  [dim]+ {remaining} more articles[/dim]")

        content = "\n".join(lines)
        heading = escape(section_titles.get(category, category))
        console.print(Panel(content, title=f"[bold]{heading}[/bold]", border_style="blue"))
        console.print()

    entries = dates_ahead_view(dates_ahead)
    if entries:
        lines = []
        for e in entries:
            source = f" [dim]{escape(e['source'])}[/dim]" if e["source"] else ""
            lines.append(f"[bold]{escape(e['label'])}[/bold] — {escape(e['text'])}{source}")
        console.print(
            Panel("\n".join(lines), title="[bold]Dates ahead[/bold]", border_style="cyan")
        )
        console.print()

    stack_lines = stack_view(stack)
    if stack_lines:
        lines = []
        for s in stack_lines:
            mark = " [bold red]security[/bold red]" if s["security"] else ""
            more = f" [dim]+{s['more']} more[/dim]" if s["more"] else ""
            text = f" — {escape(s['highlight'])}" if s["highlight"] else ""
            lines.append(
                f"[bold]{escape(s['name'])}[/bold] {escape(s['version'])}{mark}{more}{text}"
                f" [dim]{escape(s['age'])}[/dim]"
            )
        console.print(
            Panel("\n".join(lines), title="[bold]For the stack[/bold]", border_style="magenta")
        )
        console.print()

    # Health checks
    if health_checks:
        health_table = Table(title="Service Health", show_header=True, header_style="bold")
        health_table.add_column("Service")
        health_table.add_column("Status", justify="center")
        health_table.add_column("Response", justify="right")

        for check in health_checks:
            name = check.get("name", "?")
            is_up = check.get("is_up", False)
            response_ms = check.get("response_ms")

            status = Text("UP", style="green") if is_up else Text("DOWN", style="red")
            time_str = f"{response_ms:.0f}ms" if response_ms else "—"

            health_table.add_row(name, status, time_str)

        console.print(health_table)
        console.print()

    # Summary
    console.rule("[dim]End of briefing[/dim]")
    console.print(f"[dim]{len(articles)} articles across {len(categories)} categories[/dim]")
    console.print()
