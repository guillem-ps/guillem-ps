from typing import Any, Final, override
from unittest import TestCase, main as unittest_main
from tempfile import TemporaryDirectory
from pathlib import Path
from html.parser import HTMLParser
from xml.etree.ElementTree import Element, fromstring, tostring
from unittest.mock import patch
from urllib.request import Request

from profile_gen import (
    FEATURED,
    Fetch,
    Json,
    Project,
    build,
    card_data,
    ci_status,
    fetch_json,
    main,
    render_svg,
    replace_block,
)

# URL fragment -> canned JSON response, or an exception to raise.
type Responses = dict[str, Any]

RELEASE: Final[Json] = {"tag_name": "v0.7.1", "published_at": "2026-11-16T15:48:59Z"}
RUNS: Final[Json] = {"workflow_runs": [{"conclusion": "success"}]}
OK: Final[Responses] = {"releases/latest": RELEASE, "runs?": RUNS,
                        "api.codecov.io": {"totals": {"coverage": 100.0}}}
DEFAULT_README: Final[str] = "<!-- card:policy-pattern:start -->\n<!-- card:policy-pattern:end -->\n"


def fake_fetch(responses: Responses) -> Fetch:
    """
    Returns a fetch stub that answers each URL with the first canned response whose key is a substring of it.

    A response that is an Exception is raised instead of returned; an unmatched URL raises RuntimeError.
    """
    def fetch(url: str) -> Any:
        """
        Returns the canned response for a matching URL or raises the canned exception.
        """
        part: str
        response: Any
        for part, response in responses.items():
            if part in url:
                if isinstance(response, Exception):
                    raise response
                return response
        raise RuntimeError(url)
    return fetch


class BuildTests(TestCase):
    """
    End-to-end tests for build() and main(): rendering, idempotency, failure policy and the published files.
    """
    def make_root(self, readme: str = DEFAULT_README) -> Path:
        """
        Creates a temporary repo root with the given README and the real card template, removed after the test.
        """
        temp: TemporaryDirectory[str] = TemporaryDirectory()
        root: Path = Path(temp.name)
        (root / "README.md").write_text(readme)
        (root / "templates").mkdir()
        (root / "assets").mkdir()
        (root / "templates" / "card.svg.tmpl").write_text(
            (Path(__file__).parent.parent / "templates" / "card.svg.tmpl").read_text()
        )
        self.addCleanup(temp.cleanup)
        return root

    def snapshot(self, root: Path) -> dict[Path, bytes]:
        """
        Returns every file under root mapped to its bytes, to prove that a failing run wrote nothing.
        """
        return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def test_build_valid_and_idempotent(self) -> None:
        """
        build() renders valid SVG and README content, never calls the events API, and gives the same output twice for the same data.
        """
        root: Path = self.make_root()
        out: dict[Path, str] = build(root, fake_fetch(OK))
        path: Path
        content: str
        for path, content in out.items():
            if path.suffix == ".svg":
                fromstring(content)
        readme: str = out[root / "README.md"]
        self.assertIn("v0.7.1", readme)
        self.assertIn("passing", readme)
        for path, content in out.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.assertEqual(build(root, fake_fetch(OK)), out)

    def test_alt_is_quoted(self) -> None:
        """
        A hostile release tag cannot break out of the card's alt attribute and inject an HTML attribute.
        """
        root: Path = self.make_root()
        hostile: Responses = {**OK, "releases/latest": {"tag_name": 'v1" onerror="x', "published_at": "2026-01-01T00:00:00Z"}}
        readme: str = build(root, fake_fetch(hostile))[root / "README.md"]

        class ImgParser(HTMLParser):
            """
            Keeps the attributes of the last image tag.
            """
            attrs: dict[str, str | None] | None = None

            @override
            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                """
                Stores attributes when the tag is an image.
                """
                if tag == "img":
                    self.attrs = dict(attrs)

        parser: ImgParser = ImgParser()
        parser.feed(readme)
        assert parser.attrs is not None, "no <img> in README card block"
        self.assertNotIn("onerror", parser.attrs)

    def test_codecov_down_is_not_fatal(self) -> None:
        """
        A Codecov outage or an unexpected coverage shape shows "n/a" instead of failing the run.
        """
        root: Path = self.make_root()
        responses: Responses = dict(OK)
        bad_values: tuple[Any, ...] = (OSError("down"), {"totals": {"coverage": "94.3"}}, {"totals": None})
        bad: Any
        for bad in bad_values:
            responses["api.codecov.io"] = bad
            self.assertIn("n/a", build(root, fake_fetch(responses))[root / "README.md"])

    def test_invalid_coverage_is_not_rendered(self) -> None:
        """
        Non-finite and out-of-range coverage values show as n/a.
        """
        root: Path = self.make_root()
        coverage: float
        for coverage in (float("nan"), 150.0, -1.0):
            responses: Responses = {**OK, "api.codecov.io": {"totals": {"coverage": coverage}}}
            self.assertIn("n/a", build(root, fake_fetch(responses))[root / "README.md"])

    def test_github_failure_writes_nothing(self) -> None:
        """
        Any GitHub error or malformed release/runs payload makes main() return 1 and leaves every file untouched.
        """
        root: Path = self.make_root()
        broken_cases: tuple[Responses, ...] = (
            {**OK, "releases/latest": RuntimeError("404")},
            {**OK, "releases/latest": {"published_at": "2026-01-01T00:00:00Z"}},
            {**OK, "releases/latest": {"tag_name": "v1", "published_at": "garbage"}},
            {**OK, "runs?": RuntimeError("404")},
            {**OK, "runs?": {}},
            {**OK, "runs?": {"workflow_runs": None}},
        )
        broken: Responses
        for broken in broken_cases:
            before: dict[Path, bytes] = self.snapshot(root)
            with patch("sys.stderr"):
                self.assertEqual(main(root, fake_fetch(broken)), 1)
            self.assertEqual(self.snapshot(root), before)

    def test_missing_marker_writes_nothing(self) -> None:
        """
        A README without the card markers makes main() return 1 and leaves every file untouched.
        """
        root: Path = self.make_root("no markers here\n")
        before: dict[Path, bytes] = self.snapshot(root)
        with patch("sys.stderr"):
            self.assertEqual(main(root, fake_fetch(OK)), 1)
        self.assertEqual(self.snapshot(root), before)

    def test_main_writes_build_output(self) -> None:
        """
        main writes every generated file and returns success.
        """
        root: Path = self.make_root()
        expected: dict[Path, str] = build(root, fake_fetch(OK))
        self.assertEqual(main(root, fake_fetch(OK)), 0)
        path: Path
        content: str
        for path, content in expected.items():
            self.assertEqual(path.read_text(), content)

    def test_fetch_json_authentication_scope(self) -> None:
        """
        GitHub API requests receive the token and Codecov requests do not.
        """
        requests: list[Request] = []

        class Response:
            """
            Provides an empty JSON response.
            """
            def __enter__(self) -> Any:
                """
                Returns this response.
                """
                return self

            def __exit__(self, *args: Any) -> None:
                """
                Closes the response context.
                """

            def read(self) -> bytes:
                """
                Returns empty JSON bytes.
                """
                return b"{}"

        def fake_urlopen(request: Request, timeout: int) -> Response:
            """
            Records the request and returns an empty response.
            """
            requests.append(request)
            return Response()

        with patch("profile_gen.urlopen", fake_urlopen):
            fetch_json("https://api.github.com/repos/a/b", "secret")
            fetch_json("https://api.codecov.io/api/v2/github/a/repos/b/", "secret")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer secret")
        self.assertIsNone(requests[1].get_header("Authorization"))

    def test_multiple_projects_and_missing_second_marker(self) -> None:
        """
        Every project in FEATURED gets its own cards and README block; a missing marker for any of them aborts the whole run.
        """
        projects: tuple[Project, ...] = (Project("owner/first", "First project"), Project("other/second", "Second project"))
        both_markers: str = "<!-- card:first:start -->\n<!-- card:first:end -->\n<!-- card:second:start -->\n<!-- card:second:end -->\n"
        first_only: str = "<!-- card:first:start -->\n<!-- card:first:end -->\n"
        root: Path = self.make_root(both_markers)
        with patch("profile_gen.FEATURED", projects):
            output: dict[Path, str] = build(root, fake_fetch(OK))
            self.assertIn(root / "assets/card-first-light.svg", output)
            self.assertIn(root / "assets/card-second-dark.svg", output)
            self.assertIn("assets/card-first-light.svg", output[root / "README.md"])
            self.assertIn("assets/card-second-light.svg", output[root / "README.md"])
            (root / "README.md").write_text(first_only)
            before: dict[Path, bytes] = self.snapshot(root)
            with patch("sys.stderr"):
                self.assertEqual(main(root, fake_fetch(OK)), 1)
            self.assertEqual(self.snapshot(root), before)

    def test_static_assets_well_formed(self) -> None:
        """
        The hand-written hero and stack SVGs parse, have a viewBox, reference nothing external and contain their key text.
        """
        assets: Path = Path(__file__).parent.parent / "assets"
        names: tuple[str, ...] = ("hero-light.svg", "hero-dark.svg", "hero-mobile-light.svg", "hero-mobile-dark.svg",
                                  "stack-light.svg", "stack-dark.svg")
        readme: str = (Path(__file__).parent.parent / "README.md").read_text()
        name: str
        for name in names:
            self.assertIn(f"assets/{name}", readme)
            raw: str = (assets / name).read_text()
            root: Element = fromstring(raw)
            self.assertTrue(root.get("viewBox"))
            self.assertNotIn("href", raw)
            self.assertNotIn("url(", raw)
            self.assertNotIn("@import", raw)
            if name.startswith("hero-"):
                self.assertIn("Guillem Pozo Sebastián", tostring(root, encoding="unicode"))
            else:
                self.assertIn("Python", raw)
                self.assertIn("GIS", raw)

    def test_readme_has_markers(self) -> None:
        """
        The real README has start/end markers for every FEATURED project and no leftover Now section.
        """
        text: str = (Path(__file__).parent.parent / "README.md").read_text()
        marker: str
        for marker in (p.name for p in FEATURED):
            self.assertIn(f"<!-- card:{marker}:start -->", text)
            self.assertIn(f"<!-- card:{marker}:end -->", text)
        self.assertNotIn("<!-- now:start -->", text)

    def test_readme_has_intro(self) -> None:
        """
        The README contains the approved introduction.
        """
        repo: Path = Path(__file__).parent.parent
        text: str = (repo / "README.md").read_text()
        intro: str = ("I build backend systems: REST APIs, integrations between services, and the PostgreSQL "
                      "databases and Linux servers behind them. Computer Engineering, University of Girona (2025).")
        self.assertIn(intro, text)


class ProfileGenTests(TestCase):
    """
    Unit tests for the pure helpers: CI status, card data, SVG rendering and README block replacement.
    """
    def test_ci_status(self) -> None:
        """
        Maps each workflow conclusion to passing, failing or unknown; no runs at all means unknown.
        """
        cases: list[tuple[str | None, str]] = [
            ("success", "passing"), ("failure", "failing"), ("timed_out", "failing"),
            ("cancelled", "unknown"), ("skipped", "unknown"), ("startup_failure", "failing"), (None, "unknown"),
        ]
        concl: str | None
        want: str
        for concl, want in cases:
            self.assertEqual(ci_status({"workflow_runs": [{"conclusion": concl}]}), want)
        self.assertEqual(ci_status({"workflow_runs": []}), "unknown")

    def test_card_data(self) -> None:
        """
        Builds the card fields from release, runs and coverage; missing coverage shows "n/a".
        """
        data: dict[str, str] = card_data(RELEASE, RUNS, 94.31)
        self.assertEqual(data, {"version": "v0.7.1", "released": "2026-11-16", "ci": "passing", "coverage": "94%"})
        no_coverage: dict[str, str] = card_data({"tag_name": "v1", "published_at": "2026-01-01T00:00:00Z"}, {"workflow_runs": []}, None)
        self.assertEqual(no_coverage["coverage"], "n/a")

    def test_card_data_malformed(self) -> None:
        """
        A release without tag_name or with an unparseable date raises instead of producing a card.
        """
        with self.assertRaises(KeyError):
            card_data({"published_at": "2026-01-01T00:00:00Z"}, {"workflow_runs": []}, None)
        with self.assertRaises(ValueError):
            card_data({"tag_name": "v1", "published_at": "garbage"}, {"workflow_runs": []}, None)

    def test_card_data_missing_run_conclusion_is_fatal(self) -> None:
        """
        A workflow run without a conclusion is malformed GitHub data and raises.
        """
        runs: Json = {"workflow_runs": [{}]}
        with self.assertRaises(KeyError):
            card_data(RELEASE, runs, None)

    def test_project_repo_validation(self) -> None:
        """
        Project repositories accept one safe owner/name pair and reject malformed paths.
        """
        project: Project = Project("a/b", "d")
        self.assertEqual(project.repo, "a/b")
        dotted: Project = Project("a/.dotfiles", "d")
        self.assertEqual(dotted.name, ".dotfiles")
        invalid_repos: tuple[str, ...] = ("noslash", "a/b/c", "a/../x", "../x", "a/..", "a/.", "./a", "a b/c")
        repo: str
        for repo in invalid_repos:
            with self.subTest(repo=repo):
                with self.assertRaises(ValueError):
                    Project(repo, "d")

    def test_render_svg_escapes(self) -> None:
        """
        Values are XML-escaped before they are placed into the SVG template.
        """
        out: str = render_svg('<t fill="$fg">$version</t>', {"version": "v1 <&>"}, {"fg": "#000"})
        self.assertEqual(out, '<t fill="#000">v1 &lt;&amp;&gt;</t>')
        fromstring(out)

    def test_replace_block(self) -> None:
        """
        Replaces only the marked block, keeps backslashes in the body literal, and rejects missing, half,
        stray-extra or duplicated markers.
        """
        start: str = "<!-- card:policy-pattern:start -->"
        end: str = "<!-- card:policy-pattern:end -->"
        src: str = f"a\n{start}\nold\n{end}\nb"
        expected: str = f"a\n{start}\nnew\\1\n{end}\nb"
        self.assertEqual(replace_block(src, "card:policy-pattern", "new\\1"), expected)
        bad_inputs: tuple[str, ...] = (
            "no markers", f"{start}\nx", f"x\n{end}", f"{start}\nx\n{start}\ny\n{end}", f"{start}\nx\n{end}\ny\n{end}",
        )
        bad: str
        for bad in bad_inputs:
            with self.assertRaises(ValueError):
                replace_block(bad, "card:policy-pattern", "x")
        duplicate: str = src + "\n" + src
        with self.assertRaises(ValueError):
            replace_block(duplicate, "card:policy-pattern", "x")


if __name__ == "__main__":
    unittest_main()
