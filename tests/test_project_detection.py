from agent_org.api.projects import detect_commands


def test_uv_project_detects_setup_test_and_lint(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n\n[dependency-groups]\ndev = ["pytest", "ruff"]\n',
        encoding="utf-8",
    )
    assert detect_commands(tmp_path) == {
        "setup": "uv sync", "test": "uv run pytest", "lint": "uv run ruff check",
    }


def test_uv_lock_without_test_tools_only_detects_setup(tmp_path):
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    assert detect_commands(tmp_path) == {"setup": "uv sync"}


def test_pyproject_without_project_table_is_not_treated_as_uv(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.poetry]\nname = 'x'\n", encoding="utf-8")
    assert detect_commands(tmp_path) == {}


def test_node_lockfile_selects_install_command(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    assert detect_commands(tmp_path) == {"setup": "npm install"}
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    assert detect_commands(tmp_path) == {"setup": "npm ci"}
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    assert detect_commands(tmp_path) == {"setup": "pnpm install --frozen-lockfile"}
