"""Each action of a service that can write to somebody says in the settings whether it does: ``sends`` or ``publishes``.

Connection Hub refuses such an action to an agent in a project on this road, for nobody is asked there. One without a word
would be refused too, and nobody would know why.
"""

from pathlib import Path

import pytest
import yaml

SETTINGS = next(up / "deployment" / "bundles.yaml" for up in Path(__file__).resolve().parents if (up / "deployment" / "bundles.yaml").is_file())
GOES_OUT = {
    "mail": {"send", "forward"},
    "slack": {"post_message", "upload_file"},
    "linkedin": {"publish_post", "publish_image_post", "publish_video_post", "publish_document_post", "publish_article_post",
                 "publish_poll", "publish_org_post", "add_comment", "update_post_text"},
}
TAKES_AWAY = {"linkedin": {"delete_post", "delete_comment"}}   # says no word on purpose, so an agent in a project doesn't have it


def _spaces(node):
    if isinstance(node, dict):
        if isinstance(node.get("namespaces"), dict):
            yield node["namespaces"]
        for one in node.values():
            yield from _spaces(one)
    elif isinstance(node, list):
        for one in node:
            yield from _spaces(one)


@pytest.mark.parametrize("name", sorted(GOES_OUT))
def test_every_action_of_the_service_says_whether_something_goes_out(name):
    seen = set()
    for spaces in _spaces(yaml.safe_load(SETTINGS.read_text())):
        for tool in ((spaces.get(name) or {}).get("tools") or {}).values():
            for key, action in (tool.get("operations") or {}).items():
                if not key.startswith("object.action."):
                    continue
                action, short = action or {}, key.removeprefix("object.action.")
                said = [action[word] for word in ("sends", "publishes") if word in action]
                seen.add(short)
                if short in TAKES_AWAY.get(name, ()):
                    assert said == [], short
                else:
                    assert said == [short in GOES_OUT[name]], f"{name}: {short} must say whether something goes out"
    assert GOES_OUT[name] <= seen, "a new name for an action belongs into this list"


def test_what_posts_in_slack_works_only_where_its_accounts_owner_is_asked():
    """On this road nobody is asked: an agent somebody connected directly could post, or upload a file into a channel."""
    found = [{key.removeprefix("object.action.") for key, action in (tool.get("operations") or {}).items() if (action or {}).get("asked_only") is True}
             for spaces in _spaces(yaml.safe_load(SETTINGS.read_text())) for name, tool in ((spaces.get("slack") or {}).get("tools") or {}).items()
             if name in ("action", "call")]
    assert found and all(one == GOES_OUT["slack"] for one in found)
