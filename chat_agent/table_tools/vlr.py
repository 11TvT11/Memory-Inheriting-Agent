"""Parse VLR.gg tournament player stats from its HTML table."""

from pathlib import PurePosixPath
from urllib.parse import urlsplit

from bs4 import BeautifulSoup


def _text(node):
    return " ".join(node.get_text().split()) if node is not None else ""


def parse_stats(html):
    table = BeautifulSoup(html, "html.parser").select_one("table#st-table, table.st-table")
    if table is None:
        return [], []
    header_cells = table.select("thead tr > th")
    if len(header_cells) < 2:
        return [], []
    player_header, agent_header = header_cells[:2]
    if "mod-player" not in player_header.get("class", []) and _text(player_header).casefold() != "player":
        return [], []
    # Browser-saved pages may contain the client-rendered “Agents” label.
    if agent_header.get("data-col") != "agents" and _text(agent_header).casefold() not in {"agent", "agents"}:
        return [], []
    stat_headers = [_text(cell) for cell in header_cells[2:]]
    rows = []
    for row in table.select("tbody tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(header_cells):
            continue
        player = _text(cells[0].select_one(".st-pl-name"))
        if not player:
            continue
        team = _text(cells[0].select_one(".st-pl-country"))
        agents = []
        for entry in cells[1].select(".st-agent"):
            image = entry.select_one("img[src]")
            if image:
                name = PurePosixPath(urlsplit(image["src"]).path).stem
                agents.append(f"{name} {_text(entry.select_one('.st-agent-n'))}".strip())
        more = _text(cells[1].select_one(".st-agent-more"))
        if more:
            agents.append(more)
        rows.append([player, team, "; ".join(agents)] + [_text(cell) for cell in cells[2:]])
    return ["Player", "Team", "Agent"] + stat_headers, rows
