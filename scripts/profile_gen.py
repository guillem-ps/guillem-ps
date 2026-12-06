from os import environ
from json import load
from sys import stderr, exit as sys_exit
from urllib.request import urlopen, Request
from datetime import date
from pathlib import Path
from string import Template
from collections.abc import Callable
from typing import Any, Final, Literal
from math import isfinite
from dataclasses import dataclass
from xml.sax.saxutils import escape as xml_escape, quoteattr
from re import DOTALL, Pattern, compile as re_compile, escape as re_escape

GITHUB_API: Final[str] = "https://api.github.com/repos/"
CODECOV_API: Final[str] = "https://api.codecov.io/api/v2/github/"

type Json = dict[str, Any]
type Fetch = Callable[[str], Any]
type CiStatus = Literal["passing", "failing", "unknown"]

REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent
HTTP_TIMEOUT: Final[int] = 20
CARD_WIDTH: Final[int] = 420
RUNS_PER_PAGE: Final[int] = 1
ISO_DATE_LEN: Final[int] = 10
CI_COLOR: Final[dict[str, str]] = {"passing": "ok", "failing": "bad"}
CI_CONCLUSIONS: Final[dict[str, CiStatus]] = {"success": "passing", "failure": "failing", "timed_out": "failing", "startup_failure": "failing"}
REPO_PATTERN: Final[Pattern[str]] = re_compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Project:
    """
    Represents a featured repository with its GitHub repository name, description, workflow file, and branch to check for CI status.
    """
    repo: str
    description: str
    workflow: str = "test.yaml"
    branch: str = "master"

    def __post_init__(self) -> None:
        """
        Guarantees that repo contains exactly one safe owner/name pair.
        """
        parts: set[str] = set(self.repo.split("/"))
        if REPO_PATTERN.fullmatch(self.repo) is None or {".", ".."} & parts:
            raise ValueError(f"invalid repository name: {self.repo}")

    @property
    def name(self) -> str:
        """
        The repository name without its owner, e.g. "policy-pattern".
        """
        return self.repo.split("/", 1)[1]

    @property
    def owner(self) -> str:
        """
        The repository owner.
        """
        return self.repo.split("/", 1)[0]


FEATURED: Final[tuple[Project, ...]] = (
    Project("guillem-ps/policy-pattern", "embeddable ReBAC authorization engine for Python"),
)
PALETTES: Final[dict[str, dict[str, str]]] = {
    "light": {"bg": "#ffffff", "fg": "#24292f", "muted": "#57606a", "accent": "#8250df",
              "ok": "#1a7f37", "bad": "#cf222e", "border": "#d0d7de"},
    "dark": {"bg": "#0d1117", "fg": "#e6edf3", "muted": "#8b949e", "accent": "#a371f7",
             "ok": "#3fb950", "bad": "#f85149", "border": "#30363d"},
}


def ci_status(runs: Json) -> CiStatus:
    """
    Determines the CI status of the repositories based on the latest workflow run conclusion.
    """
    runs_list: list[Json] = runs["workflow_runs"]  # missing or null → fatal (malformed GitHub data)

    conclusion: str | None = runs_list[0]["conclusion"] if len(runs_list) > 0 else None
    return CI_CONCLUSIONS.get(conclusion, "unknown") if conclusion is not None else "unknown"


def card_data(release: Json, runs: Json, coverage: float | None) -> dict[str, str]:
    """
    Calculates the data to be displayed on the profile card of a featured repository,
    including version, release date, CI status, and coverage percentage.
    """
    version: str = release["tag_name"]
    published_at: str = release["published_at"]
    released: str = date.fromisoformat(published_at[:ISO_DATE_LEN]).isoformat()
    ci: CiStatus = ci_status(runs)
    coverage_str: str = f"{coverage:.0f}%" if coverage is not None else "n/a"

    return {
        "version": version,
        "released": released,
        "ci": ci,
        "coverage": coverage_str,
    }


def render_svg(template: str, data: dict[str, str], palette: dict[str, str]) -> str:
    """
    Renders an SVG template with the given data and color palette, escaping any special characters in the data to ensure valid XML output.
    """
    return Template(template).substitute(**palette, **{k: xml_escape(v, {'"': "&quot;"}) for k, v in data.items()})


def replace_block(text: str, name: str, body: str) -> str:
    """
    Replaces a block of text in the given text, delimited by markers with the given name, with the provided body.

    Returns the modified text.
    Raises a ValueError unless exactly one matching marker pair is found.
    """
    start: str = f"<!-- {name}:start -->"
    end: str = f"<!-- {name}:end -->"
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError(f"expected exactly one start and one end marker for {name}")

    pattern: Pattern[str] = re_compile(re_escape(start) + r".*?" + re_escape(end), DOTALL)
    replaced: str
    count: int
    replaced, count = pattern.subn(lambda _: f"{start}\n{body}\n{end}", text)
    if count != 1:
        raise ValueError(f"expected exactly one marker pair for {name}, found {count}")

    return replaced


def fetch_json(url: str, token: str | None = None) -> Any:
    """
    Fetches JSON data from the given URL, optionally using a GitHub token for authentication if the URL is for the GitHub API. 
    
    Returns the parsed JSON data.
    """
    headers: dict[str, str] = {"User-Agent": "profile-readme-bot"}
    if token and url.startswith(GITHUB_API):
        headers["Authorization"] = f"Bearer {token}"

    request: Request = Request(url, headers=headers)
    with urlopen(request, timeout=HTTP_TIMEOUT) as response:
        return load(response)


def get_coverage(fetch: Fetch, project: Project) -> float | None:
    """
    Gets the coverage percentage from Codecov for a featured repository.
    
    Returns None if the coverage cannot be retrieved or is not a valid number.
    """
    try:
        name: str
        name = project.name
        url: str = f"{CODECOV_API}{project.owner}/repos/{name}/"
        value: Any = fetch(url)["totals"]["coverage"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    coverage: float
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    coverage = float(value)
    return coverage if isfinite(coverage) and 0 <= coverage <= 100 else None


def build(root: Path, fetch: Fetch) -> dict[Path, str]:
    """
    Builds the profile README and card SVGs for every repository in FEATURED.
    """
    template: str = (root / "templates" / "card.svg.tmpl").read_text()
    rendered: dict[Path, str] = {}
    readme: str = (root / "README.md").read_text()
    project: Project
    for project in FEATURED:
        base_url: str = f"{GITHUB_API}{project.repo}"
        release: Json = fetch(f"{base_url}/releases/latest")
        runs: Json = fetch(f"{base_url}/actions/workflows/{project.workflow}/runs?branch={project.branch}&status=completed&per_page={RUNS_PER_PAGE}")
        data: dict[str, str] = card_data(release, runs, get_coverage(fetch, project))

        project_data: dict[str, str] = {**data, "name": project.name, "description": project.description}
        theme: str
        palette: dict[str, str]
        for theme, palette in PALETTES.items():
            theme_data: dict[str, str] = {**project_data, "ci_color": palette[CI_COLOR.get(data["ci"], "muted")]}
            rendered[root / f"assets/card-{project.name}-{theme}.svg"] = render_svg(template, theme_data, palette)

        alt: str = quoteattr(
            f"{project.name}: {project.description}. Release {data['version']} "
            f"({data['released']}), CI {data['ci']}, coverage {data['coverage']}."
        )
        card: str = (f'<a href="https://github.com/{project.repo}"><picture><source media="(prefers-color-scheme: dark)" '
                f'srcset="assets/card-{project.name}-dark.svg"><img src="assets/card-{project.name}-light.svg" '
                f'width="{CARD_WIDTH}" alt={alt}></picture></a>')
        readme = replace_block(readme, f"card:{project.name}", card)

    rendered[root / "README.md"] = readme

    return rendered


def main(root: Path = REPO_ROOT, fetch: Fetch | None = None) -> int:
    """
    Runs the generator and writes only the files whose content changed.

    Returns 0 on success, or 1 without writing anything if any GitHub request or the README markers fail.
    """
    if fetch is None:
        token: str | None = environ.get("GITHUB_TOKEN")
        fetch = lambda url: fetch_json(url, token)
    try:
        output: dict[Path, str] = build(root, fetch)
    except Exception as exc:
        print(f"profile generator: {exc}", file=stderr)
        return 1
    path: Path
    content: str
    for path, content in output.items():
        if not path.exists() or path.read_text() != content:
            path.write_text(content)
    return 0


if __name__ == "__main__":
    sys_exit(main())
