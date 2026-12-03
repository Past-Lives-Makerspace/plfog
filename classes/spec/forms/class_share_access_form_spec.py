"""BDD specs for ClassShareAccessForm, the class preview's Access select (#1433)."""

from __future__ import annotations

from classes.forms import ClassShareAccessForm


def describe_class_share_access_form():
    def it_reads_anyone_with_the_link(db):
        form = ClassShareAccessForm({"access": "link"})
        assert form.is_valid()
        assert form.anyone_with_link() is True

    def it_reads_private(db):
        form = ClassShareAccessForm({"access": "private"})
        assert form.is_valid()
        assert form.anyone_with_link() is False

    def it_refuses_a_value_outside_the_two_choices(db):
        form = ClassShareAccessForm({"access": "everyone"})
        assert not form.is_valid()
        assert "access" in form.errors

    def it_refuses_a_missing_choice(db):
        assert not ClassShareAccessForm({}).is_valid()
