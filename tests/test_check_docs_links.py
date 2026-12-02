import runpy
from pathlib import Path

checker = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_docs_links.py"))
parse_page = checker["parse_page"]
link_problem = checker["link_problem"]


def test_relative_links_and_anchors(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    source = tmp_path / "README.md"
    source.write_text("""<a href="docs/guide.md#your-first-step-1">Guide</a>
<img src="docs/dashboard.png" alt="Dashboard">

[guide]: docs/guide.md#custom

[Reference link][guide]

```md
[This is an example](missing.md)
```
""")
    (docs / "guide.md").write_text(
        "## Your **first** step!\n\n## Your `first` step!\n\n<a id=\"custom\"></a>\n",
    )
    (docs / "dashboard.png").touch()

    links, _ = parse_page(source)
    assert [link for _, link in links] == [
        "docs/guide.md#your-first-step-1", "docs/dashboard.png", "docs/guide.md#custom",
    ]
    assert all(link_problem(tmp_path, source, link) is None for _, link in links)


def test_missing_targets_and_anchors(tmp_path):
    source = tmp_path / "README.md"
    source.write_text("# First steps\n")

    assert link_problem(tmp_path, source, "#first-steps") is None
    assert link_problem(tmp_path, source, "#missing") == "missing anchor"
    assert link_problem(tmp_path, source, "moved.md") == "missing target inside the repository"
    assert link_problem(tmp_path, source, "https://example.com/moved.md#missing") is None
