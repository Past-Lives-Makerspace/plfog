"""The Graph API client Instagram publishing goes through (#1545, ``social.meta``). ``respx`` stands in for Meta."""

from __future__ import annotations

import logging
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from social import meta

TOKEN = "tok-Quarrowind-secret"
IG = "17841400000000001"
GRAPH = meta.GRAPH_URL


@pytest.fixture(autouse=True)
def graph():
    """respx on for every spec here: a request with no route raises, so nothing reaches Meta.

    (A ``@respx.mock`` on a ``describe_`` block does not reach its ``it_`` functions.)
    """
    with respx.mock(assert_all_mocked=True) as router:
        yield router


@pytest.fixture
def on(settings):
    settings.META_SYSTEM_USER_TOKEN = TOKEN
    settings.META_IG_USER_ID = IG
    return settings


def _form(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


def describe_is_configured():
    def it_is_on_with_the_token_and_the_account(graph, on):
        assert meta.is_configured() is True

    @pytest.mark.parametrize("blank", ["META_SYSTEM_USER_TOKEN", "META_IG_USER_ID"])
    def it_is_off_while_either_is_blank(graph, on, blank):
        setattr(on, blank, "")
        assert meta.is_configured() is False
        with pytest.raises(meta.MetaNotConfigured):
            meta.publish("c1")


def describe_containers():
    def it_makes_a_carousel_child_with_the_token_in_the_header_alone(graph, on):
        route = graph.post(f"{GRAPH}/{IG}/media").respond(json={"id": "c1"})
        assert meta.create_child("https://r2.test/a.jpg?sig", video=False) == "c1"
        request = route.calls.last.request
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert TOKEN not in str(request.url) and "r2.test" not in str(request.url)
        assert _form(request) == {"image_url": "https://r2.test/a.jpg?sig", "is_carousel_item": "true"}

    def it_makes_a_video_child(graph, on):
        route = graph.post(f"{GRAPH}/{IG}/media").respond(json={"id": "c2"})
        meta.create_child("https://r2.test/v.mp4", video=True)
        assert _form(route.calls.last.request) == {
            "media_type": "VIDEO",
            "video_url": "https://r2.test/v.mp4",
            "is_carousel_item": "true",
        }

    def it_makes_the_carousel_from_its_children_in_order_with_the_caption(graph, on):
        route = graph.post(f"{GRAPH}/{IG}/media").respond(json={"id": "car"})
        assert meta.create_carousel(["c1", "c2"], "Hello #kilns") == "car"
        assert _form(route.calls.last.request) == {
            "media_type": "CAROUSEL",
            "children": "c1,c2",
            "caption": "Hello #kilns",
        }

    def it_makes_a_single_photo(graph, on):
        route = graph.post(f"{GRAPH}/{IG}/media").respond(json={"id": "s1"})
        meta.create_single("https://r2.test/a.jpg", video=False, caption="One")
        assert _form(route.calls.last.request) == {"image_url": "https://r2.test/a.jpg", "caption": "One"}

    def it_makes_a_single_video_a_reel(graph, on):
        route = graph.post(f"{GRAPH}/{IG}/media").respond(json={"id": "s2"})
        meta.create_single("https://r2.test/v.mp4", video=True, caption="One")
        assert _form(route.calls.last.request) == {
            "media_type": "REELS",
            "video_url": "https://r2.test/v.mp4",
            "caption": "One",
        }


def describe_publishing():
    def it_reads_a_containers_status(graph, on):
        route = graph.get(f"{GRAPH}/car").respond(json={"status_code": "FINISHED", "status": "Finished: done"})
        assert meta.status("car") == ("FINISHED", "Finished: done")
        assert route.calls.last.request.url.params["fields"] == "status_code,status"

    def it_reads_a_status_with_no_description(graph, on):
        graph.get(f"{GRAPH}/car").respond(json={"status_code": "IN_PROGRESS"})
        assert meta.status("car") == ("IN_PROGRESS", "")

    def it_publishes_a_container(graph, on):
        route = graph.post(f"{GRAPH}/{IG}/media_publish").respond(json={"id": "m1"})
        assert meta.publish("car") == "m1"
        assert _form(route.calls.last.request) == {"creation_id": "car"}

    def it_reads_the_permalink(graph, on):
        graph.get(f"{GRAPH}/m1").respond(json={"permalink": "https://www.instagram.com/p/Abc/"})
        assert meta.permalink("m1") == "https://www.instagram.com/p/Abc/"

    def it_lists_the_newest_posts(graph, on):
        route = graph.get(f"{GRAPH}/{IG}/media").respond(json={"data": [{"id": "m1"}]})
        assert meta.recent_media(limit=5) == [{"id": "m1"}]
        params = route.calls.last.request.url.params
        assert (params["fields"], params["limit"]) == ("id,caption,permalink", "5")


def describe_errors():
    def it_gives_metas_own_words_for_a_refusal(graph, on):
        graph.post(f"{GRAPH}/{IG}/media").respond(
            400,
            json={
                "error": {
                    "message": "Invalid parameter",
                    "error_user_msg": "The aspect ratio is not supported.",
                    "code": 100,
                }
            },
        )
        with pytest.raises(meta.MetaError) as raised:
            meta.create_single("https://r2.test/a.jpg", video=False, caption="")
        assert (raised.value.reason, raised.value.transient) == ("The aspect ratio is not supported.", False)

    def it_falls_back_to_metas_message(graph, on):
        graph.get(f"{GRAPH}/car").respond(400, json={"error": {"message": "Unsupported get request.", "code": 100}})
        with pytest.raises(meta.MetaError, match="Unsupported get request."):
            meta.status("car")

    @pytest.mark.parametrize(
        "error", [{"code": 4, "message": "Rate"}, {"code": 1, "message": "x", "is_transient": True}]
    )
    def it_treats_a_rate_limit_or_a_temporary_error_as_worth_retrying(graph, on, error):
        graph.post(f"{GRAPH}/{IG}/media_publish").respond(400, json={"error": error})
        with pytest.raises(meta.MetaError) as raised:
            meta.publish("car")
        assert raised.value.transient is True

    def it_treats_a_server_error_with_no_body_as_worth_retrying(graph, on):
        graph.post(f"{GRAPH}/{IG}/media_publish").respond(502, text="Bad gateway")
        with pytest.raises(meta.MetaError) as raised:
            meta.publish("car")
        assert (raised.value.reason, raised.value.transient) == ("Instagram answered 502.", True)

    def it_treats_an_error_in_a_200_as_an_error(graph, on):
        graph.post(f"{GRAPH}/{IG}/media_publish").respond(200, json={"error": {"message": "Nope", "code": 100}})
        with pytest.raises(meta.MetaError, match="Nope"):
            meta.publish("car")

    def it_never_lets_the_token_into_an_error_or_the_log(graph, on, caplog):
        caplog.set_level(logging.DEBUG)
        graph.post(f"{GRAPH}/{IG}/media").mock(side_effect=httpx.ConnectError(f"boom {TOKEN}"))
        with pytest.raises(meta.MetaError) as raised:
            meta.create_child("https://r2.test/a.jpg?sig", video=False)
        assert raised.value.transient is True and raised.value.reason == "Couldn't reach Instagram (ConnectError)."
        assert TOKEN not in str(raised.value) and raised.value.__cause__ is None
        assert TOKEN not in caplog.text and "r2.test" not in caplog.text


def describe_posted_media():
    def it_lists_the_newest_posts_with_their_files(graph, on):
        route = graph.get(f"{GRAPH}/{IG}/media").respond(json={"data": [{"id": "m1"}]})
        assert meta.posted_media(limit=7) == [{"id": "m1"}]
        request = route.calls.last.request
        assert (request.url.params["fields"], request.url.params["limit"]) == (meta.POSTED_FIELDS, "7")
        # thumbnail_url too: a Reel with licensed music comes back with no media_url, only its cover.
        assert "children{media_type,media_url,thumbnail_url}" in meta.POSTED_FIELDS
        assert meta.POSTED_FIELDS.split(",children")[0].endswith("media_url,thumbnail_url")
        assert request.headers["Authorization"] == f"Bearer {TOKEN}" and TOKEN not in str(request.url)


def describe_download():
    def it_fetches_instagrams_file_with_no_token(graph, on):
        route = graph.get("https://cdn.test/reel.mp4").respond(content=b"reel bytes")
        assert meta.download("https://cdn.test/reel.mp4") == b"reel bytes"
        assert "Authorization" not in route.calls.last.request.headers

    def it_counts_a_refused_file_as_try_again_later(graph, on):
        graph.get("https://cdn.test/gone.mp4").respond(403)
        with pytest.raises(meta.MetaError, match="answered 403") as raised:
            meta.download("https://cdn.test/gone.mp4")
        assert raised.value.transient

    def it_counts_an_unreachable_file_server_as_try_again_later(graph, on):
        graph.get("https://cdn.test/slow.mp4").mock(side_effect=httpx.ConnectTimeout("slow"))
        with pytest.raises(meta.MetaError, match="ConnectTimeout") as raised:
            meta.download("https://cdn.test/slow.mp4")
        assert raised.value.transient
