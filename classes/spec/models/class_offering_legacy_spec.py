from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile

from classes.factories import CategoryFactory, ClassOfferingFactory


def _image_file(name: str = "cat.png") -> SimpleUploadedFile:
    # Minimal PNG signature, enough for ImageField without a validating PIL pass.
    return SimpleUploadedFile(name, BytesIO(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).getvalue(), content_type="image/png")


def describe_ClassOffering():
    def describe_hero_image_url():
        def it_is_the_uploaded_file(db):
            offering = ClassOfferingFactory()
            assert offering.hero_image_url == offering.image.url

        def it_is_empty_with_no_photo_of_its_own_even_when_the_category_has_one(db):
            category = CategoryFactory(hero_image=_image_file())
            offering = ClassOfferingFactory(image="", category=category)
            assert category.hero_image
            assert offering.hero_image_url == ""

    def describe_has_hero_photo():
        def it_is_true_for_an_upload(db):
            assert ClassOfferingFactory().has_hero_photo is True

        def it_is_false_with_neither(db):
            assert ClassOfferingFactory(image="").has_hero_photo is False

    def describe_legacy_fields():
        def it_has_legacy_cms_id_defaulting_to_empty(db):
            offering = ClassOfferingFactory()
            assert offering.legacy_cms_id == ""

        def it_allows_instructor_to_be_null(db):
            offering = ClassOfferingFactory(instructor=None)
            offering.refresh_from_db()
            assert offering.instructor is None

        def it_persists_legacy_cms_id(db):
            offering = ClassOfferingFactory(legacy_cms_id="node-abc-123")
            offering.refresh_from_db()
            assert offering.legacy_cms_id == "node-abc-123"
