"""The first model in help(sde), the repository and the wheel must agree."""

import ast
import doctest
from pathlib import Path

import sde

ROOT = Path(__file__).resolve().parents[2]


def test_first_model_runs_as_printed() -> None:
    assert sde.__doc__
    example = doctest.DocTestParser().get_doctest(sde.__doc__, {}, "sde", sde.__file__, 0)
    assert example.examples
    source = "".join(item.source for item in example.examples)
    for page in (ROOT / "README.md", ROOT / "python/README.md"):
        snippet = page.read_text(encoding="utf-8").split("```python\n", 1)[1].split("```", 1)[0]
        assert ast.dump(ast.parse(snippet)) == ast.dump(ast.parse(source)), page

    sde.clear_registry()
    try:
        result = doctest.DocTestRunner().run(example, compileflags=0)
        assert result.failed == 0
        assert example.examples[-1].want == "2058b939ede6b13c\n"
    finally:
        sde.clear_registry()
