"""BDD specs for hub forms."""

from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from hub.forms import ProfileSettingsForm
from tests.membership.factories import MemberFactory, MembershipPlanFactory


def _real_png_bytes() -> bytes:
    """A genuine PNG (~hundreds of bytes) that the form's ImageField accepts via Pillow.

    Big enough to trip the size validator once ``MAX_UPLOAD_IMAGE_BYTES`` is lowered.
    """
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (32, 32), (200, 120, 40)).save(buf, "PNG")
    return buf.getvalue()


@pytest.mark.django_db
def describe_profile_settings_form():
    def it_hides_new_members_from_the_directory_by_default():
        from membership.models import Member

        member = Member(membership_plan=MembershipPlanFactory(), full_legal_name="Private by default")
        assert member.show_in_directory is False

    def it_accepts_valid_data():
        member = MemberFactory(full_legal_name="Test User")
        form = ProfileSettingsForm({"preferred_name": "Testy", "phone": "555-1234"}, instance=member)

        assert form.is_valid()

    def it_accepts_blank_fields():
        member = MemberFactory(full_legal_name="Test User")
        form = ProfileSettingsForm({"preferred_name": "", "phone": ""}, instance=member)

        assert form.is_valid()

    def it_rejects_phone_exceeding_max_length():
        member = MemberFactory(full_legal_name="Test User")
        form = ProfileSettingsForm({"preferred_name": "Ok", "phone": "x" * 21}, instance=member)

        assert not form.is_valid()
        assert "phone" in form.errors

    def it_saves_to_member_instance():
        member = MemberFactory(full_legal_name="Test User")
        form = ProfileSettingsForm({"preferred_name": "Nick", "phone": "555-0000"}, instance=member)
        form.is_valid()
        saved = form.save()

        assert saved.preferred_name == "Nick"
        assert saved.phone == "555-0000"

    def it_only_includes_expected_fields():
        form = ProfileSettingsForm()
        assert list(form.fields.keys()) == [
            "preferred_name",
            "pronouns",
            "phone",
            "discord_handle",
            "about_me",
            "birth_month",
            "birth_day",
            "birth_year",
            "profile_photo",
            "show_in_directory",
            "name_shown_to_members",
            "show_on_space_map",
            "open_for_commissions",
            "commission_note",
            "marketing_opt_in",
            "instructor_bio",
            "hero_crop",
            "show_pronouns",
            "show_phone",
            "show_email",
            "show_discord_handle",
            "show_about_me",
            "show_profile_photo",
            "show_skills",
            "show_birthday",
        ]

    def describe_marketing_opt_in():
        def it_saves_true_when_the_member_picks_yes():
            member = MemberFactory(full_legal_name="Marketing User")
            form = ProfileSettingsForm({"preferred_name": "MU", "marketing_opt_in": "True"}, instance=member)
            assert form.is_valid(), form.errors
            assert form.save().marketing_opt_in is True

        def it_saves_false_when_the_member_picks_no():
            member = MemberFactory(full_legal_name="Marketing User", marketing_opt_in=True)
            form = ProfileSettingsForm({"preferred_name": "MU", "marketing_opt_in": "False"}, instance=member)
            assert form.is_valid(), form.errors
            assert form.save().marketing_opt_in is False

        def it_defaults_to_false_when_the_field_is_missing_from_the_post():
            member = MemberFactory(full_legal_name="Marketing User")
            form = ProfileSettingsForm({"preferred_name": "MU"}, instance=member)
            assert form.is_valid(), form.errors
            assert form.save().marketing_opt_in is False

        def it_preselects_the_member_current_answer():
            member = MemberFactory(full_legal_name="Marketing User", marketing_opt_in=True)
            form = ProfileSettingsForm(instance=member)
            assert form["marketing_opt_in"].value() is True

    def describe_show_on_space_map():
        def it_defaults_off_for_a_new_member():
            assert MemberFactory().show_on_space_map is False

        def it_saves_the_opt_in_when_checked():
            member = MemberFactory(full_legal_name="Map User")
            form = ProfileSettingsForm({"preferred_name": "MU", "show_on_space_map": "on"}, instance=member)
            assert form.is_valid(), form.errors
            assert form.save().show_on_space_map is True

        def it_clears_the_opt_in_when_the_box_is_unchecked():
            member = MemberFactory(full_legal_name="Map User", show_on_space_map=True)
            form = ProfileSettingsForm({"preferred_name": "MU"}, instance=member)
            assert form.is_valid(), form.errors
            assert form.save().show_on_space_map is False

        def it_preselects_the_member_current_answer():
            member = MemberFactory(full_legal_name="Map User", show_on_space_map=True)
            form = ProfileSettingsForm(instance=member)
            assert form["show_on_space_map"].value() is True

    def it_writes_visibility_flags_into_directory_visibility_json():
        member = MemberFactory(full_legal_name="Visibility User")
        form = ProfileSettingsForm(
            {
                "preferred_name": "VU",
                "show_phone": "on",
                "show_email": "on",
                # pronouns, discord_handle, about_me, profile_photo intentionally unchecked
            },
            instance=member,
        )
        assert form.is_valid(), form.errors
        saved = form.save()
        assert saved.directory_visibility == {
            "pronouns": False,
            "phone": True,
            "email": True,
            "discord_handle": False,
            "about_me": False,
            "profile_photo": False,
            "skills": False,
            "birthday": False,
        }
        assert saved.is_public("phone") is True
        assert saved.is_public("about_me") is False
        # Missing key still defaults to public:
        assert saved.is_public("nonexistent") is True

    def it_initializes_visibility_flags_from_member_state():
        member = MemberFactory(
            full_legal_name="Init User",
            directory_visibility={"phone": False, "email": True},
        )
        form = ProfileSettingsForm(instance=member)
        assert form.fields["show_phone"].initial is False
        assert form.fields["show_email"].initial is True
        # Unset key defaults to True (public):
        assert form.fields["show_pronouns"].initial is True

    def describe_invalid_photo_does_not_lose_other_edits():
        def it_flags_only_the_photo_when_the_upload_is_too_large(settings):
            settings.MAX_UPLOAD_IMAGE_BYTES = 10  # smaller than the real PNG below
            member = MemberFactory(full_legal_name="Photo User")
            photo = SimpleUploadedFile("big.png", _real_png_bytes(), content_type="image/png")
            form = ProfileSettingsForm(
                {"preferred_name": "Pho", "about_me": "hi"},
                {"profile_photo": photo},
                instance=member,
            )
            assert form.is_valid() is False
            assert form.has_only_photo_errors is True
            assert set(form.errors) == {"profile_photo"}
            assert "MB" in form.photo_error

        def it_persists_text_and_visibility_while_discarding_the_rejected_photo(settings):
            settings.MAX_UPLOAD_IMAGE_BYTES = 10
            member = MemberFactory(full_legal_name="Photo User", about_me="")
            photo = SimpleUploadedFile("big.png", _real_png_bytes(), content_type="image/png")
            form = ProfileSettingsForm(
                {"preferred_name": "Pho", "discord_handle": "eddy", "about_me": "new bio", "show_phone": "on"},
                {"profile_photo": photo},
                instance=member,
            )
            assert form.is_valid() is False
            assert form.has_only_photo_errors is True

            saved = form.save_keeping_existing_photo()
            saved.refresh_from_db()
            assert saved.preferred_name == "Pho"
            assert saved.discord_handle == "eddy"
            assert saved.about_me == "new bio"
            assert saved.is_public("phone") is True
            assert saved.is_public("about_me") is False
            assert not saved.profile_photo  # the rejected upload is never written

        def it_does_not_treat_a_clean_form_as_a_photo_only_error():
            member = MemberFactory(full_legal_name="Clean User")
            form = ProfileSettingsForm({"preferred_name": "Ok"}, instance=member)
            assert form.is_valid() is True
            assert form.has_only_photo_errors is False

        def it_does_not_treat_a_text_error_as_a_photo_only_error():
            member = MemberFactory(full_legal_name="Text Err")
            form = ProfileSettingsForm({"preferred_name": "Ok", "phone": "x" * 21}, instance=member)
            assert form.is_valid() is False
            assert form.has_only_photo_errors is False


def describe_push_test_form():
    def it_resolves_a_member_email_to_the_user(db):
        from django.contrib.auth.models import User

        from hub.forms import PushTestForm

        user = User.objects.create_user(username="pt", email="pt@example.com")
        form = PushTestForm({"email": "pt@example.com"})
        assert form.is_valid(), form.errors
        assert form.cleaned_data["user"] == user

    def it_rejects_an_email_with_no_account(db):
        from hub.forms import PushTestForm

        form = PushTestForm({"email": "ghost@example.com"})
        assert not form.is_valid()
        assert "email" in form.errors


def describe_DeleteAccountConfirmForm():
    def it_is_valid_when_the_exact_word_is_typed():
        from hub.forms import DeleteAccountConfirmForm

        form = DeleteAccountConfirmForm({"confirm_text": "DELETE"})
        assert form.is_valid(), form.errors
        assert form.cleaned_data["confirm_text"] == "DELETE"

    def it_strips_surrounding_whitespace_before_comparing():
        from hub.forms import DeleteAccountConfirmForm

        form = DeleteAccountConfirmForm({"confirm_text": "  DELETE  "})
        assert form.is_valid(), form.errors
        assert form.cleaned_data["confirm_text"] == "DELETE"

    def it_rejects_a_lowercase_word():
        from hub.forms import DeleteAccountConfirmForm

        form = DeleteAccountConfirmForm({"confirm_text": "delete"})
        assert not form.is_valid()
        assert "confirm_text" in form.errors

    def it_rejects_a_different_word():
        from hub.forms import DeleteAccountConfirmForm

        form = DeleteAccountConfirmForm({"confirm_text": "REMOVE"})
        assert not form.is_valid()
        assert "confirm_text" in form.errors

    def it_rejects_a_blank_value():
        from hub.forms import DeleteAccountConfirmForm

        form = DeleteAccountConfirmForm({"confirm_text": ""})
        assert not form.is_valid()
        assert "confirm_text" in form.errors


@pytest.mark.django_db
def describe_instructor_profile_form():
    """The teaching portal's own view of the member photo + instructor bio."""

    def it_edits_only_the_two_public_instructor_fields():
        """The photo, its crop box and the bio; nothing the settings page owns."""
        from hub.forms import InstructorProfileForm

        assert set(InstructorProfileForm().fields) == {"profile_photo", "hero_crop", "instructor_bio"}

    def it_saves_the_bio():
        from hub.forms import InstructorProfileForm

        member = MemberFactory(full_legal_name="Bio Writer")
        form = InstructorProfileForm({"instructor_bio": "I throw pots."}, instance=member)
        assert form.is_valid(), form.errors
        form.save().refresh_from_db()
        member.refresh_from_db()
        assert member.instructor_bio == "I throw pots."

    def it_leaves_the_rest_of_the_profile_untouched():
        """It renders two fields, so it must not blank the ones the settings page owns."""
        from hub.forms import InstructorProfileForm

        member = MemberFactory(full_legal_name="Full Profile", preferred_name="Pip", about_me="Hello there")
        form = InstructorProfileForm({"instructor_bio": "New bio."}, instance=member)
        assert form.is_valid(), form.errors
        form.save()
        member.refresh_from_db()
        assert member.preferred_name == "Pip"
        assert member.about_me == "Hello there"

    def it_keeps_the_bio_when_the_photo_is_rejected(settings):
        from hub.forms import InstructorProfileForm

        settings.MAX_UPLOAD_IMAGE_BYTES = 10
        member = MemberFactory(full_legal_name="Photo Instructor", preferred_name="Zed")
        photo = SimpleUploadedFile("big.png", _real_png_bytes(), content_type="image/png")
        form = InstructorProfileForm({"instructor_bio": "Kept."}, {"profile_photo": photo}, instance=member)
        assert form.is_valid() is False
        assert form.has_only_photo_errors is True

        saved = form.save_keeping_existing_photo()
        saved.refresh_from_db()
        assert saved.instructor_bio == "Kept."
        assert saved.preferred_name == "Zed"
        assert not saved.profile_photo


@pytest.mark.django_db
def describe_instructor_contact_form():
    def it_defaults_a_brand_new_row_to_showing_on_the_instructor_page():
        """The tab shows one list, so a link added there is on the instructor page."""
        from hub.forms import InstructorContactFormSet

        member = MemberFactory(full_legal_name="Linker")
        formset = InstructorContactFormSet(instance=member, prefix="contacts")
        assert formset.empty_form["show_on_instructor_page"].value() is True

    def it_leaves_an_existing_rows_own_choice_alone():
        from membership.models import MemberContact

        from hub.forms import InstructorContactForm

        member = MemberFactory(full_legal_name="Linker Two")
        contact = MemberContact.objects.create(
            member=member, label="Site", value="https://example.test", show_on_instructor_page=False
        )
        form = InstructorContactForm(instance=contact)
        assert form["show_on_instructor_page"].value() is False
