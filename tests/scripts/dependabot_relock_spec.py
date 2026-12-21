"""Dependabot pip PRs are relocked with `make lock` and pushed as the bot (#1809).

The workflow runs on pull_request_target and holds BOT_PAT, so these pin the guards that keep
that token away from anything but Dependabot's own lockfile PRs and the final push.
"""

import pathlib
import re

WORKFLOWS = pathlib.Path(__file__).resolve().parents[2] / ".github" / "workflows"


def _workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text()


def describe_dependabot_relock():
    def it_runs_only_for_dependabot_prs_from_this_repository():
        workflow = _workflow("dependabot-relock.yml")
        assert "github.event.pull_request.user.login == 'dependabot[bot]'" in workflow
        assert "github.event.pull_request.head.repo.full_name == github.repository" in workflow

    def it_leaves_a_pr_alone_when_it_changes_more_than_requirements_files():
        workflow = _workflow("dependabot-relock.yml")
        assert r"grep -vE '^requirements(-dev)?\.(in|txt)$'" in workflow
        steps_after_scope = workflow.split("- name: Only dependency files changed", 1)[1]
        assert steps_after_scope.count("if: steps.scope.outputs.ok == 'true'") == 4

    def it_keeps_bot_pat_out_of_every_step_but_the_push():
        workflow = _workflow("dependabot-relock.yml")
        assert workflow.count("secrets.BOT_PAT") == 1
        push_step = workflow.split("- name: Push the relock", 1)[1]
        assert "secrets.BOT_PAT" in push_step
        assert "persist-credentials: false" in workflow

    def it_pins_the_same_uv_as_the_ci_lock_check():
        relock = re.findall(r"uv==[\d.]+", _workflow("dependabot-relock.yml"))
        ci = re.findall(r"uv==[\d.]+", _workflow("ci.yml"))
        assert relock and relock == ci
