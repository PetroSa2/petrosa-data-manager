"""Regression tests for the post-#1110 GitOps deployment checkout."""

from pathlib import Path

import pytest

WORKFLOW_FILES = (
    Path(__file__).parents[1] / ".github" / "workflows" / "deploy.yml",
    Path(__file__).parents[1] / ".github" / "workflows" / "manual-deploy.yml",
)


def test_gitops_workflows_link_umbrella_scripts_before_rebase():
    for workflow_path in WORKFLOW_FILES:
        workflow = workflow_path.read_text()
        checkout = workflow.index("repository: PetroSa2/petrosa\n")
        rebase = workflow.index("run: ./scripts/gitops-rebase-main.sh")

        assert checkout < rebase
        assert "path: .agent-tooling" in workflow[checkout:rebase]
        assert "clean: false" in workflow[checkout:rebase]
        assert (
            "ln -sfn ../.agent-tooling/scripts petrosa_k8s/scripts"
            in workflow[checkout:rebase]
        )
        assert (
            "test -f petrosa_k8s/scripts/gitops-rebase-main.sh"
            in workflow[checkout:rebase]
        )


# Mirrors `non_image_paths` in config/sensitive-paths.json of the umbrella
# repository (PetroSa2/petrosa). Change both together.
NON_IMAGE_PATHS = ["**/*.md", "docs/**", "tests/**", ".github/**"]


def _deploy():
    import yaml

    return yaml.safe_load(WORKFLOW_FILES[0].read_text())


def _image_filter():
    step = next(
        s
        for s in _deploy()["jobs"]["detect-changes"]["steps"]
        if s.get("id") == "filter"
    )
    assert step["with"]["predicate-quantifier"] == "every"
    return yaml_filters(step)["image"]


def yaml_filters(step):
    import yaml

    return yaml.safe_load(step["with"]["filters"])


def _glob(pattern):
    import re

    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


def _is_image(path, patterns):
    # "every" quantifier: a file counts when it matches all patterns.
    return all(
        bool(_glob(p.lstrip("!")).match(path)) != p.startswith("!") for p in patterns
    )


def test_image_filter_negations_equal_pinned_non_image_paths():
    patterns = _image_filter()
    assert patterns[0] == "**"
    assert [p[1:] for p in patterns[1:]] == NON_IMAGE_PATHS
    assert all(p.startswith("!") for p in patterns[1:])


def test_create_release_is_gated_on_image_filter():
    jobs = _deploy()["jobs"]
    assert jobs["detect-changes"]["outputs"]["image"]
    assert "detect-changes" in jobs["create-release"]["needs"]
    assert "outputs.image == 'true'" in jobs["create-release"]["if"]
    assert "skipped" in jobs["notify"]["if"]
    assert "skipped" in jobs["cleanup"]["if"]


def test_image_filter_changed_file_table():
    patterns = _image_filter()
    deploys = [
        "data_manager/api/app.py",
        "constants.py",
        "requirements.txt",
        "Dockerfile",
        "VERSION",
        "dashboard/src/App.tsx",
        "scripts/run.sh",
        "pyproject.toml",
        "README.markdown",
    ]
    skips = [
        "README.md",
        "docs/a/b.md",
        "docs/diagram.png",
        "tests/test_x.py",
        "tests/data/x.json",
        ".github/workflows/deploy.yml",
        "data_manager/NOTES.md",
    ]
    for path in deploys:
        assert _is_image(path, patterns), path
    for path in skips:
        assert not _is_image(path, patterns), path
    # A push is image when any changed file is an image file (mixed push).
    assert any(_is_image(p, patterns) for p in ["tests/test_x.py", "constants.py"])


def test_image_inputs_copied_by_dockerfile_are_not_non_image():
    patterns = _image_filter()
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text()
    copied = [
        line.split()[1]
        for line in dockerfile.splitlines()
        if line.startswith("COPY ") and "--from" not in line
    ]
    assert copied
    for src in copied:
        probe = src + "x.py" if src.endswith("/") else src
        assert _is_image(probe, patterns), src


@pytest.mark.parametrize(
    ("workflow", "version_ref"),
    [
        ("deploy.yml", "${{ steps.version.outputs.version }}"),
        ("manual-deploy.yml", "${{ steps.bump_version.outputs.new_version }}"),
    ],
)
def test_every_image_push_is_followed_by_the_guard_step(
    workflow: str, version_ref: str
) -> None:
    """Every pushed image gets only a candidate tag, and the guard promotes the version tag (shared-workflows#39)."""
    import yaml

    root = next(
        p
        for p in Path(__file__).resolve().parents
        if (p / ".github" / "workflows" / workflow).exists()
    )
    deploy = yaml.safe_load((root / ".github" / "workflows" / workflow).read_text())
    pins = "PetroSa2/petrosa-shared-workflows/.github/actions/guard-image-tag@"
    pushes = 0
    for job in deploy["jobs"].values():
        steps = job.get("steps", [])
        for index, step in enumerate(steps):
            if "docker/build-push-action" not in step.get("uses", ""):
                continue
            if step["with"].get("push") is not True:
                continue
            pushes += 1
            tags = str(step["with"]["tags"])
            assert "candidate-${{ github.run_id }}-${{ github.run_attempt }}" in tags
            assert "steps.version.outputs.version" not in tags
            assert "steps.bump_version.outputs.new_version" not in tags
            assert "steps.meta.outputs.tags" not in tags
            assert ":latest" not in tags
            # Only 'run:' steps (retry wait, final failure check) and a retry
            # push of the same action may sit between a push and its guard.
            guard = next(
                st
                for st in steps[index + 1 :]
                if "docker/build-push-action" not in st.get("uses", "") and "uses" in st
            )
            assert guard["uses"].startswith(pins)
            assert len(guard["uses"].split("@")[1]) == 40
            assert guard["with"]["target-tag"] == version_ref
            assert guard["with"]["candidate-tag"].startswith("candidate-")
            assert "if" not in guard
            assert "continue-on-error" not in guard
            assert job["concurrency"]["cancel-in-progress"] is False
    assert pushes >= 1
