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
        assert steps_after_scope.count("if: steps.scope.outputs.ok == 'true'") == 3

    def it_relocks_in_a_job_that_holds_no_secret():
        # make lock can run package build code, which could plant a git hook or config (#1810).
        relock_job = _workflow("dependabot-relock.yml").split("\n  push:\n", 1)[0]
        assert "secrets." not in relock_job
        assert "persist-credentials: false" in relock_job

    def it_pushes_only_the_lockfiles_from_a_clean_checkout_with_hooks_off():
        push_job = _workflow("dependabot-relock.yml").split("\n  push:\n", 1)[1]
        assert "if: needs.relock.outputs.changed == 'true'" in push_job
        assert push_job.count("secrets.BOT_PAT") == 1
        assert "persist-credentials: false" in push_job
        assert "-c core.hooksPath=/dev/null -c core.fsmonitor=false" in push_job
        assert "commit --no-verify" in push_job
        assert "push --no-verify" in push_job

    def it_shows_bot_pat_to_no_other_step():
        assert _workflow("dependabot-relock.yml").count("secrets.BOT_PAT") == 1

    def it_pins_the_same_uv_as_the_ci_lock_check():
        relock = re.findall(r"uv==[\d.]+", _workflow("dependabot-relock.yml"))
        ci = re.findall(r"uv==[\d.]+", _workflow("ci.yml"))
        assert relock and relock == ci
