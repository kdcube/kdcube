# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter

"""LinkedIn tool declarations for the productivity MCP surface.

A member's own profile: posts of every kind, comments, changing and deleting them. A file is uploaded first and only
named in the call, so the person who is asked can open it before it goes out. The organization page needs an app of its
own at LinkedIn and isn't here.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Any

from pydantic import Field

from kdcube_ai_app.apps.chat.sdk.integrations.linkedin.delivery import (
    LINKEDIN_POST_MAX_CHARS,
    escape_little_text,
    strip_markdown,
    utf16_length,
)
from kdcube_ai_app.apps.chat.sdk.integrations.linkedin.tools import (
    LINKEDIN_POST_CLAIM,
    LINKEDIN_PROFILE_CLAIM,
    LINKEDIN_PROVIDER_ID,
    LinkedInTools,
)
from connection_hub.mcp_metadata import (
    destructive_annotations,
    read_only_annotations,
    write_annotations,
)

EnforceTool = Callable[[str, str, str], Awaitable[dict[str, Any] | None]]


def _of_a_member(label: str, description: str, **says: Any) -> dict[str, Any]:
    return {"label": label, "description": description, "says": says, "connections": {"delegated_to_kdcube": {
        "connected_accounts": [{"provider_id": LINKEDIN_PROVIDER_ID, "claims": [LINKEDIN_POST_CLAIM]}]}}}


Account = Annotated[str, Field(description="Optional connected account id when several are connected.")]
Visible = Annotated[str, Field(description="PUBLIC or CONNECTIONS.")]
Body = Annotated[str, Field(description="Post body, at most 3000 characters. LinkedIn renders plain text only.")]
_POSTS_AT = "https://www.linkedin.com/feed/update/"
_POST = re.compile(re.escape(_POSTS_AT) + r"(urn:li:(?:share|ugcPost):[0-9]{1,30})/?")
Post = Annotated[str, Field(max_length=200, description=(
    "The post's address, ret.permalink of the publishing tool: https://www.linkedin.com/feed/update/urn:li:share:7123456789. "
    "The person who is asked opens it."))]
_FILES = "uploaded before with productivity_linkedin_request_upload: [{staged_ref, filename, size, sha256}]"

# A file goes only where the person asked opened it.
_ASKED = {"publishes": True, "asked_only": True}
# Which post is changed says only its address: the person who is asked opens it.
_CHANGES = {**_ASKED, "opens": {"post": _POSTS_AT}}
_SHOWN = {**_ASKED, "not_given": ["files"], "shown_files": ["files"]}

LINKEDIN_PRODUCTIVITY_TOOLS: dict[str, dict[str, Any]] = {
    # No connected_accounts requirement: this reads KDCube's own connection
    # records and calls no LinkedIn API, matching object.list on the linkedin
    # namespace. Declaring a claim here would resolve an account before the
    # caller has one to name, and the tool takes no account_id to name it with.
    "productivity_linkedin_accounts": {
        "grants": [LINKEDIN_PROFILE_CLAIM],
        "label": "List LinkedIn accounts",
        "description": "List the user's connected LinkedIn accounts.",
    },
    "productivity_linkedin_profile": {
        "label": "Read LinkedIn profile",
        "description": "Read the connected LinkedIn member's own profile.",
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": LINKEDIN_PROVIDER_ID, "claims": [LINKEDIN_PROFILE_CLAIM]},
                ],
            },
        },
    },
    "productivity_linkedin_post": {
        "label": "Publish a LinkedIn post",
        "description": "Publish a text post as the connected LinkedIn member.",
        "says": {"publishes": True},
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": LINKEDIN_PROVIDER_ID, "claims": [LINKEDIN_POST_CLAIM]},
                ],
            },
        },
    },
    "productivity_linkedin_comment": {
        "label": "Comment on a LinkedIn post",
        "description": "Add a comment to a LinkedIn post as the connected member.",
        "says": {"publishes": True},
        "connections": {
            "delegated_to_kdcube": {
                "connected_accounts": [
                    {"provider_id": LINKEDIN_PROVIDER_ID, "claims": [LINKEDIN_POST_CLAIM]},
                ],
            },
        },
    },
    "productivity_linkedin_post_image": _of_a_member(
        "Publish a LinkedIn post with images", "Publishes a post with images on your LinkedIn profile.",
        publishes=True, not_given=["files", "staged_refs"], shown_files=["files"]),
    "productivity_linkedin_post_article": _of_a_member(
        "Publish a LinkedIn post with a link", "Publishes a post with a link and its preview on your LinkedIn profile.", **_SHOWN),
    "productivity_linkedin_post_poll": _of_a_member(
        "Publish a LinkedIn poll", "Publishes a poll on your LinkedIn profile.", **_ASKED),
    "productivity_linkedin_post_document": _of_a_member(
        "Publish a document on LinkedIn", "Publishes a PDF, Word or PowerPoint file on your LinkedIn profile.", **_SHOWN),
    "productivity_linkedin_post_video": _of_a_member(
        "Publish a video on LinkedIn", "Publishes a video on your LinkedIn profile.", **_SHOWN),
    "productivity_linkedin_edit_post": _of_a_member(
        "Change the text of a LinkedIn post", "Replaces the text of one of your LinkedIn posts.", **_CHANGES),
    "productivity_linkedin_delete_post": _of_a_member(
        "Delete a LinkedIn post", "Deletes one of your LinkedIn posts for good, with its comments and reactions.", **_CHANGES),
    "productivity_linkedin_delete_comment": _of_a_member(
        "Delete a LinkedIn comment", "Deletes one of your LinkedIn comments for good.", **_CHANGES),
    "productivity_linkedin_request_upload": _of_a_member(
        "Upload a file for LinkedIn", "Gets the address for one file that a LinkedIn post will carry.", place_for_files=True),
}


def register_linkedin_tools(
    *,
    mcp: Any,
    tool_annotations_type: Any,
    enforce: EnforceTool,
    with_files: Callable[..., Awaitable[dict[str, Any]]],
    place: Callable[[str, str], Awaitable[dict[str, Any]]],
) -> None:
    """Register LinkedIn account reads and bounded write actions."""

    ToolAnnotations = tool_annotations_type
    _enforce = enforce
    linkedin = LinkedInTools()

    def _refused(tool: str, code: str, message: str) -> dict[str, Any]:
        return {"ok": False, "ret": {}, "error": {"code": code, "where": tool, "retryable": False, "message": message}}

    def _too_long(tool: str, text: str) -> dict[str, Any] | None:
        """What was approved goes out whole or not at all: LinkedIn's limit counts the text as it is sent."""
        if utf16_length(escape_little_text(strip_markdown(text))) <= LINKEDIN_POST_MAX_CHARS:
            return None
        return _refused(tool, "text_too_long", f"A post has at most {LINKEDIN_POST_MAX_CHARS} characters. Nothing was changed.")

    def _urn(tool: str, post: str) -> tuple[str, dict[str, Any] | None]:
        found = _POST.fullmatch(post.strip())
        return (found[1], None) if found else ("", _refused(
            tool, "post_address_expected", "Give the post's address as ret.permalink named it, so that the person can open it. "
            "Nothing was changed."))

    def _count(tool: str, files: list[dict[str, Any]] | None, least: int, most: int) -> dict[str, Any] | None:
        if isinstance(files or [], list) and least <= len(files or []) <= most:
            return None
        said = f"exactly {least}" if least == most else f"{least} to {most}"
        return _refused(tool, "files_not_as_asked", f"Name {said} uploaded files in `files`. Nothing was published.")

    async def _publish(tool: str, files: list[dict[str, Any]] | None,
                       run: Callable[[list[dict[str, Any]]], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        """``run`` with the very bytes of the files the call names; the kind of a file is read from its name."""
        async def loaded(text: str) -> dict[str, Any]:
            def one(entry: Mapping[str, Any]) -> dict[str, Any]:
                return {"filename": entry["filename"], "data": base64.b64decode(entry["content_base64"])}
            return await run([one(entry) for entry in json.loads(text)] if text else [])
        return await with_files(tool, files, "", loaded)

    @mcp.tool(
        name="productivity_linkedin_accounts",
        title="List LinkedIn accounts",
        description=(
            "List the approving user's connected LinkedIn accounts. Use this to pick an "
            "account_id before publishing when several accounts are connected. Returns "
            "{ok, error, ret}; ret={accounts:[{account_id,display_name,email,status,claims,"
            "author_urn}],count}."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="List LinkedIn accounts"),
        structured_output=False,
    )
    async def _productivity_linkedin_accounts() -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_accounts", "list", "")
        if denial is not None:
            return denial
        return await linkedin.list_linkedin_accounts()

    @mcp.tool(
        name="productivity_linkedin_profile",
        title="Read LinkedIn profile",
        description=(
            "Read the connected LinkedIn member's own profile. LinkedIn exposes no other "
            "members' profiles and no people search to this integration. Returns "
            "{ok, error, ret}; ret={subject,name,email,account_id,author_urn}."
        ),
        annotations=read_only_annotations(ToolAnnotations, title="Read LinkedIn profile"),
        structured_output=False,
    )
    async def _productivity_linkedin_profile(
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when several are connected."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_profile", "get", account_id)
        if denial is not None:
            return denial
        return await linkedin.get_linkedin_profile(account_id=account_id)

    @mcp.tool(
        name="productivity_linkedin_post",
        title="Publish a LinkedIn post",
        description=(
            "Publish a text post to the approving user's LinkedIn feed. Markdown is "
            "stripped and the text is truncated to 3000 characters. Returns "
            "{ok, error, ret}; ret={post_urn,permalink,account_id,author,image_count}. "
            "Pass post_urn to productivity_linkedin_comment to comment on it."
        ),
        annotations=write_annotations(ToolAnnotations, title="Publish a LinkedIn post"),
        structured_output=False,
    )
    async def _productivity_linkedin_post(
        text: Annotated[
            str,
            Field(description="Post body. LinkedIn renders plain text only."),
        ],
        visibility: Annotated[
            str,
            Field(description="PUBLIC or CONNECTIONS."),
        ] = "PUBLIC",
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when several are connected."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_post", "action", account_id)
        if denial is not None:
            return denial
        return await linkedin.post_linkedin_update(
            text=text, visibility=visibility, account_id=account_id
        )

    @mcp.tool(
        name="productivity_linkedin_post_image",
        title="Publish a LinkedIn post with images",
        description=(
            "Publish a post with 1 to 10 images to the approving user's LinkedIn feed. Attach each image by "
            "naming it in `files`. Returns {ok, error, ret}; ret={post_urn,permalink,"
            "account_id,author,image_count}. When ret.outcome_unknown is true, look on LinkedIn before you try again."
        ),
        annotations=write_annotations(
            ToolAnnotations, title="Publish a LinkedIn post with images"
        ),
        structured_output=False,
    )
    async def _productivity_linkedin_post_image(
        text: Annotated[
            str,
            Field(description="Post body. LinkedIn renders plain text only."),
        ],
        files: Annotated[list[dict[str, Any]] | None, Field(description=f"The images in their order, {_FILES}.")] = None,
        staged_refs: Annotated[
            list[str],
            Field(description="Images staged through the linkedin namespace, for a host without `files`."),
        ] = [],
        alt_texts: Annotated[
            list[str],
            Field(description="Alt text per image, positional."),
        ] = [],
        visibility: Annotated[str, Field(description="PUBLIC or CONNECTIONS.")] = "PUBLIC",
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when several are connected."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_post_image", "action", account_id)
        if denial is not None:
            return denial
        if files or not staged_refs:
            wrong = _count("productivity_linkedin_post_image", files, 1, 10) or _too_long("productivity_linkedin_post_image", text)
            return wrong or await _publish("productivity_linkedin_post_image", files, lambda images: linkedin.publish(
                text=text, files=images, alt_texts=alt_texts or [], visibility=visibility, account_id=account_id))
        return await linkedin.publish_staged(
            text=text,
            staged_refs=staged_refs or [],
            alt_texts=alt_texts or [],
            visibility=visibility,
            account_id=account_id,
        )

    @mcp.tool(
        name="productivity_linkedin_comment",
        title="Comment on a LinkedIn post",
        description=(
            "Add a comment to a LinkedIn post as the approving user. post_urn is the value "
            "returned by productivity_linkedin_post, for example urn:li:share:7123456789. "
            "Returns {ok, error, ret}; ret={comment_id,comment_urn,post_urn,account_id}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Comment on a LinkedIn post"),
        structured_output=False,
    )
    async def _productivity_linkedin_comment(
        post_urn: Annotated[
            str,
            Field(description="Target post URN, e.g. urn:li:share:7123456789."),
        ],
        text: Annotated[str, Field(description="Comment text.")],
        account_id: Annotated[
            str,
            Field(description="Optional connected account id when several are connected."),
        ] = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_comment", "action", account_id)
        if denial is not None:
            return denial
        return await linkedin.comment_on_linkedin_post(
            post_urn=post_urn, text=text, account_id=account_id
        )


    @mcp.tool(
        name="productivity_linkedin_request_upload",
        title="Upload a file for LinkedIn",
        description=(
            "Get the address for one file that a LinkedIn post will carry. POST the bytes there within its time, then name the file "
            "in `files` of the publishing tool with ret.staged_ref, ret.filename, its size and its sha256. Nothing is published by "
            "this. Returns {ok, error, ret}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Upload a file for LinkedIn"),
        structured_output=False,
    )
    async def _productivity_linkedin_request_upload(
        filename: Annotated[str, Field(max_length=255, description="The file's name with its ending, such as plan.pdf.")],
        account_id: Account = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_request_upload", "action", account_id)
        return denial if denial is not None else await place(filename, "productivity_linkedin_request_upload")

    @mcp.tool(
        name="productivity_linkedin_post_article",
        title="Publish a LinkedIn post with a link",
        description=(
            "Publish a post with a link and its preview card to the approving user's LinkedIn feed. The card shows what you give "
            "here: LinkedIn doesn't read the page. Returns {ok, error, ret}; ret={post_urn,permalink,account_id}. When "
            "ret.outcome_unknown is true, look on LinkedIn before you try again."
        ),
        annotations=write_annotations(ToolAnnotations, title="Publish a LinkedIn post with a link"),
        structured_output=False,
    )
    async def _productivity_linkedin_post_article(
        text: Body,
        link: Annotated[str, Field(max_length=2000, description="The page's https address.")],
        title: Annotated[str, Field(max_length=400, description="The title on the card.")],
        description: Annotated[str, Field(max_length=4000, description="A line under the title.")] = "",
        files: Annotated[list[dict[str, Any]] | None, Field(description=f"At most one image for the card, {_FILES}.")] = None,
        image_text: Annotated[str, Field(max_length=4000, description="What the image shows, for who can't see it.")] = "",
        visibility: Visible = "PUBLIC",
        account_id: Account = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_post_article", "action", account_id) or _count(
            "productivity_linkedin_post_article", files, 0, 1) or _too_long("productivity_linkedin_post_article", text)
        return denial or await _publish("productivity_linkedin_post_article", files, lambda images: linkedin.publish(
            text=text, files=images, alt_texts=[image_text] if images else [], visibility=visibility, account_id=account_id,
            article={"source": link, "title": title, "description": description, "thumbnail_alt": image_text if images else ""}))

    @mcp.tool(
        name="productivity_linkedin_post_poll",
        title="Publish a LinkedIn poll",
        description=(
            "Publish a poll to the approving user's LinkedIn feed. A poll can't be changed later. Returns {ok, error, ret}; "
            "ret={post_urn,permalink,account_id}. When ret.outcome_unknown is true, look on LinkedIn before you try again."
        ),
        annotations=write_annotations(ToolAnnotations, title="Publish a LinkedIn poll"),
        structured_output=False,
    )
    async def _productivity_linkedin_post_poll(
        text: Body,
        question: Annotated[str, Field(max_length=140, description="The question, at most 140 characters.")],
        options: Annotated[list[str], Field(min_length=2, max_length=4, description="2 to 4 answers, at most 30 characters each.")],
        duration: Annotated[str, Field(description="ONE_DAY, THREE_DAYS, SEVEN_DAYS or FOURTEEN_DAYS.")] = "SEVEN_DAYS",
        visibility: Visible = "PUBLIC",
        account_id: Account = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_post_poll", "action", account_id) or _too_long(
            "productivity_linkedin_post_poll", text)
        return denial if denial is not None else await linkedin.publish_poll(
            text=text, question=question, options=options, duration=duration, visibility=visibility, account_id=account_id)

    @mcp.tool(
        name="productivity_linkedin_post_document",
        title="Publish a document on LinkedIn",
        description=(
            "Publish a post with one PDF, Word or PowerPoint file, at most 25 MB, to the approving user's LinkedIn feed. Attach it "
            "by naming it in `files`. Returns {ok, error, ret}; "
            "ret={post_urn,permalink,account_id}. When ret.outcome_unknown is true, look on LinkedIn before you try again."
        ),
        annotations=write_annotations(ToolAnnotations, title="Publish a document on LinkedIn"),
        structured_output=False,
    )
    async def _productivity_linkedin_post_document(
        text: Body,
        title: Annotated[str, Field(max_length=400, description="The document's title, as readers see it.")],
        files: Annotated[list[dict[str, Any]] | None, Field(description=f"The one document, {_FILES}.")] = None,
        visibility: Visible = "PUBLIC",
        account_id: Account = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_post_document", "action", account_id) or _count(
            "productivity_linkedin_post_document", files, 1, 1) or _too_long("productivity_linkedin_post_document", text)
        return denial or await _publish("productivity_linkedin_post_document", files, lambda one: linkedin.publish_document(
            text=text, file=one[0], title=title, visibility=visibility, account_id=account_id))

    @mcp.tool(
        name="productivity_linkedin_post_video",
        title="Publish a video on LinkedIn",
        description=(
            "Publish a post with one MP4 video, 75 KB to 25 MB, to the approving user's LinkedIn feed. Attach it by "
            "naming it in `files`. LinkedIn shows it once it has worked it through. Returns "
            "{ok, error, ret}; ret={post_urn,permalink,account_id}. When ret.outcome_unknown is true, look on LinkedIn before you "
            "try again."
        ),
        annotations=write_annotations(ToolAnnotations, title="Publish a video on LinkedIn"),
        structured_output=False,
    )
    async def _productivity_linkedin_post_video(
        text: Body,
        files: Annotated[list[dict[str, Any]] | None, Field(description=f"The one video, {_FILES}.")] = None,
        title: Annotated[str, Field(max_length=400, description="The video's title.")] = "",
        visibility: Visible = "PUBLIC",
        account_id: Account = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_post_video", "action", account_id) or _count(
            "productivity_linkedin_post_video", files, 1, 1) or _too_long("productivity_linkedin_post_video", text)
        return denial or await _publish("productivity_linkedin_post_video", files, lambda one: linkedin.publish_video(
            text=text, file=one[0], title=title, visibility=visibility, account_id=account_id))

    @mcp.tool(
        name="productivity_linkedin_edit_post",
        title="Change the text of a LinkedIn post",
        description=(
            "Replace the text of a post the approving user published. Its link, images, document or video stay as they are. Returns "
            "{ok, error, ret}; ret={post_urn,updated,account_id}."
        ),
        annotations=write_annotations(ToolAnnotations, title="Change the text of a LinkedIn post"),
        structured_output=False,
    )
    async def _productivity_linkedin_edit_post(post: Post, text: Body, account_id: Account = "") -> dict[str, Any]:
        tool = "productivity_linkedin_edit_post"
        denial = await _enforce(tool, "action", account_id) or _too_long(tool, text)
        post_urn, wrong = _urn(tool, post)
        denial = denial or wrong
        return denial if denial is not None else await linkedin.update_linkedin_post_text(
            post_urn=post_urn, text=text, account_id=account_id)

    @mcp.tool(
        name="productivity_linkedin_delete_post",
        title="Delete a LinkedIn post",
        description=(
            "Delete a post the approving user published, with its comments and reactions. This can't be undone. Returns "
            "{ok, error, ret}; ret={post_urn,deleted,account_id}."
        ),
        annotations=destructive_annotations(ToolAnnotations, title="Delete a LinkedIn post"),
        structured_output=False,
    )
    async def _productivity_linkedin_delete_post(post: Post, account_id: Account = "") -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_delete_post", "action", account_id)
        post_urn, wrong = _urn("productivity_linkedin_delete_post", post)
        denial = denial or wrong
        return denial if denial is not None else await linkedin.delete_linkedin_post(post_urn=post_urn, account_id=account_id)

    @mcp.tool(
        name="productivity_linkedin_delete_comment",
        title="Delete a LinkedIn comment",
        description=(
            "Delete a comment the approving user wrote. This can't be undone. comment_id is what productivity_linkedin_comment "
            "returned. Returns {ok, error, ret}; ret={post_urn,comment_id,deleted,account_id}."
        ),
        annotations=destructive_annotations(ToolAnnotations, title="Delete a LinkedIn comment"),
        structured_output=False,
    )
    async def _productivity_linkedin_delete_comment(
        post: Post,
        comment_id: Annotated[str, Field(max_length=30, description="The comment's id, digits only.")],
        account_id: Account = "",
    ) -> dict[str, Any]:
        denial = await _enforce("productivity_linkedin_delete_comment", "action", account_id)
        post_urn, wrong = _urn("productivity_linkedin_delete_comment", post)
        if not wrong and not (comment_id.isascii() and comment_id.isdigit()):
            wrong = _refused("productivity_linkedin_delete_comment", "comment_id_expected",
                             "Give the comment's id, digits only. Nothing was changed.")
        denial = denial or wrong
        return denial if denial is not None else await linkedin.delete_linkedin_comment(
            post_urn=post_urn, comment_id=comment_id, account_id=account_id)


__all__ = ["LINKEDIN_PRODUCTIVITY_TOOLS", "register_linkedin_tools"]
