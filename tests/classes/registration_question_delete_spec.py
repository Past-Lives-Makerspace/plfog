"""Delete Question on the Registration Questions page refuses a question people have answered (#1808)."""

from __future__ import annotations

import pytest
from django.urls import reverse

from classes.factories import RegistrationFactory
from classes.models import RegistrationAnswer, RegistrationQuestion
from classes.views import QUESTION_HAS_ANSWERS_ON_PAGE

pytestmark = pytest.mark.django_db


def _delete(client, question):
    return client.post(reverse("classes:admin_registration_question_delete", kwargs={"pk": question.pk}), follow=True)


def describe_delete_question():
    def it_keeps_an_answered_question_and_says_to_retire_it(admin_user, client):
        question = RegistrationQuestion.objects.create(prompt="How did you hear about us?")
        RegistrationAnswer.objects.create(registration=RegistrationFactory(), question=question, answer_text="A friend")
        client.force_login(admin_user)

        response = _delete(client, question)

        assert response.status_code == 200
        assert RegistrationQuestion.objects.filter(pk=question.pk).exists()
        assert RegistrationAnswer.objects.filter(question=question).count() == 1
        shown = [str(m) for m in response.context["messages"]]
        assert shown == [QUESTION_HAS_ANSWERS_ON_PAGE]
        assert "uncheck Active" in QUESTION_HAS_ANSWERS_ON_PAGE

    def it_deletes_an_unanswered_question(admin_user, client):
        question = RegistrationQuestion.objects.create(prompt="Any allergies?")
        client.force_login(admin_user)

        response = _delete(client, question)

        assert response.status_code == 200
        assert not RegistrationQuestion.objects.filter(pk=question.pk).exists()
        assert [str(m) for m in response.context["messages"]] == ["Registration question deleted."]

    def it_says_up_front_which_questions_cannot_be_deleted(admin_user, client):
        answered = RegistrationQuestion.objects.create(prompt="How did you hear about us?")
        RegistrationAnswer.objects.create(registration=RegistrationFactory(), question=answered, answer_text="A friend")
        RegistrationQuestion.objects.create(prompt="Any allergies?")
        client.force_login(admin_user)

        page = client.get(reverse("classes:admin_registration_questions")).content.decode()

        assert "Existing answers from past registrations will be kept" not in page
        assert page.count("People have already answered this question, so it cannot be deleted.") == 1
        assert page.count("The question will be permanently removed.") == 1
