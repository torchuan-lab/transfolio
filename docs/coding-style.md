# TransFolio Coding Style

TransFolio follows the Google Python Style Guide for readability and adapts its
import and formatting conventions to the existing codebase. Apply these rules
to new and changed code. [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html)

## Layout and naming

- Use four spaces for indentation, one statement per line, and spaces around
  binary operators. Wrap expressions inside parentheses and use trailing commas
  in multiline collections and argument lists.
- Aim for 80 columns. Long URLs, generated values, and strings whose exact text
  matters can exceed that target. Use `ruff format` for new Python files or files
  already being reformatted as part of the change.
- Use `snake_case` for modules, functions, methods, and variables,
  `PascalCase` for classes, and `UPPER_CASE` for constants. Prefix internal
  names with a single underscore when the module or class needs that distinction.
  Use lowercase `kebab-case` for Markdown filenames and non-Python directories.
- Prefer descriptive names from the problem domain, such as `evidence_path`
  and `source_version`. Keep functions focused on one operation and use explicit
  control flow when a comprehension would hide validation or error handling.

## Imports and types

- Put imports after the module docstring. Group `__future__`, standard library,
  third-party, and project imports in that order. Let Ruff sort each group.
  Explicit relative imports within `knowledge_wiki` and direct imports of clear
  names such as `Path` are permitted.
- Use Python 3.11-compatible syntax and standard-library APIs in the core engine.
  Import optional adapter dependencies at the point of use and give callers an
  actionable fallback if a dependency is unavailable.
- Annotate parameters and returns in new or changed public functions. Use
  `list[str]`, `Path | None`, and other built-in type syntax where it describes
  the contract. Choose concrete types at boundaries and validate dynamic data
  before the rest of the code relies on it.
- Use immutable defaults. When a function needs a fresh mutable value, initialize
  it in the function. Make arguments keyword-only when a positional call would
  obscure their meaning.

## Docstrings and comments

- Write English docstrings for public modules, classes, and functions. Start with
  a one-line summary. In longer docstrings, add `Args:`, `Returns:` or `Yields:`,
  and `Raises:` sections where they describe behavior that callers need to know.
  Document units, side effects, or invariants when the signature alone leaves
  them ambiguous.
- Write English comments to explain intent. Cite an external constraint or detail
  the invariant that a future edit could break. Update or remove stale comments
  when the code changes.

```python
import hashlib
from pathlib import Path


def hash_evidence(path: Path) -> str:
    """Return the SHA-256 digest of the original evidence bytes.

    Args:
        path: Local evidence file to hash.

    Raises:
        OSError: The evidence file could not be opened or read.
    """
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()
```

## Errors, resources, and side effects

- Catch the exceptions you can handle and keep the protected block small. Use
  `raise` to propagate the current exception and `raise NewError(...) from exc`
  when translating it. For user-actionable failures, reuse the established
  `WikiError` codes and provide structured `repair_hints`.
- Use context managers for files, sockets, and other scoped resources. Always
  specify a finite timeout for HTTP requests and subprocesses. Use explicit
  UTF-8 encoding for project text and binary I/O when exact bytes are part of
  evidence or integrity verification.
- Preserve the supported CLI output, exit codes, and MCP contract. Keep
  machine-readable output on `stdout` and diagnostic logging on `stderr`.
  Keep secret values out of output, logs, configuration, and Vault data.
- Keep Vault writes in the existing Git transaction paths. Preserve stable
  output ordering, verbatim evidence, and deterministic citation anchors.
  Verify behavior changes with offline tests. Cover failure paths when an
  operation can be retried or leave partial state. [Engineering invariants](../AGENTS.md)

## Tests, shell scripts, and workflows

- Use standard-library `unittest` and temporary directories. Inject fetchers or
  mock external services so tests run offline. Keep Benchmark v1's fixtures,
  tasks, reference data, and gate intact.
- Quote Bash expansions that can contain spaces and pass arguments with `"$@"`
  when forwarding them. For GitHub Actions, pass event-supplied values through
  step environment variables and quote them in shell commands.

## Enforcement

CI runs Ruff on the repository's maintained Python code, Bash syntax checks and
ShellCheck on `install.sh`, and actionlint on GitHub Actions workflows. The Ruff
configuration excludes the frozen `benchmarks/v1/` tree. The 80-column target,
docstring quality, type contracts, and project invariants are reviewed in code
review. Use a rule-specific suppression with a local explanation when an
intentional exception is necessary. [Local lint commands](../CONTRIBUTING.md#code-style-and-lint)
