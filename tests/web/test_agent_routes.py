"""The Settings page's Agents section: its routes over a real agents folder."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from chief.config import ToolProfile
from chief.subagents import AgentRegistry
from chief.web.agent_routes import build_agent_routes

HELPER = (
    "---\nname: helper\ndescription: d\ntools: [read_file]\ndeny_tools: [shell]\n"
    "effort: high\nmine: 1\n---\nDo it.\n"
)
GROUPS = {"full": ToolProfile(allow=("*",)), "diary": ToolProfile(allow=("reply",))}


class _Page:
    def __init__(self, root: Path) -> None:
        self.root = root
        routes = build_agent_routes(
            root, lambda: (["Everyday", "Deep"], "Everyday"), lambda: GROUPS
        )
        transport = httpx.ASGITransport(app=Starlette(routes=routes))
        self.client = httpx.AsyncClient(transport=transport, base_url="http://web")

    async def read(self) -> dict[str, Any]:
        body: dict[str, Any] = (await self.client.get("/agents")).json()
        return body

    async def agent(self, file: str) -> dict[str, Any]:
        agents = (await self.read())["agents"]
        return next(a for a in agents if a["file"] == file)

    async def save(self, file: str = "", **changes: Any) -> httpx.Response:
        """Save as the page does: what it showed, with ``changes``."""
        shown: dict[str, Any] = {
            "name": "",
            "description": "",
            "instructions": "",
            "groups": [],
            "model": "",
            "version": "",
        }
        if file:
            agent = await self.agent(file)
            shown = {key: agent[key] for key in shown}
        return await self.client.post(
            "/agents/save", json={**shown, "file": file, **changes}
        )

    async def delete(self, file: str, version: str) -> httpx.Response:
        body = {"file": file, "version": version}
        return await self.client.post("/agents/delete", json=body)


@pytest.fixture
def page(tmp_path: Path) -> _Page:
    root = tmp_path / "agents"
    root.mkdir()
    (root / "helper.md").write_text(HELPER)
    return _Page(root)


def _refused(reply: httpx.Response, words: str) -> None:
    assert reply.status_code == 409, reply.text
    assert words in reply.text


async def test_an_existing_file_shows_as_it_is(page: _Page) -> None:
    body = await page.read()
    helper = body["agents"][0]

    assert (body["groups"], body["profiles"], body["default"]) == (
        ["readonly", "diary", "full"],
        ["Everyday", "Deep"],
        "Everyday",
    )
    assert (helper["name"], helper["description"], helper["instructions"]) == (
        "helper",
        "d",
        "Do it.",
    )
    assert (helper["groups"], helper["model"], helper["problem"]) == ([], "", "")
    assert helper["extra"] == {
        "tools": ["read_file"],
        "deny_tools": ["shell"],
        "effort": "high",
    }


async def test_a_save_keeps_what_the_page_does_not_show(page: _Page) -> None:
    reply = await page.save(
        "helper.md", instructions="Other.", model="Deep", groups=["diary"]
    )

    assert reply.status_code == 200, reply.text
    assert (page.root / "helper.md").read_text() == (
        "---\nname: helper\ndescription: d\ntools: [read_file]\n"
        "deny_tools: [shell]\neffort: high\nmine: 1\n"
        'permission_groups: ["diary"]\nmodel: "Deep"\n---\n\nOther.\n'
    )


async def test_saving_nothing_new_leaves_the_file_alone(page: _Page) -> None:
    assert (await page.save("helper.md")).status_code == 200
    assert (page.root / "helper.md").read_text() == HELPER


async def test_a_new_agent_is_the_same_as_the_chat_on_the_default(
    page: _Page,
) -> None:
    reply = await page.save(name="Night owl", description="x", instructions="Hoot.")

    assert reply.status_code == 200, reply.text
    made = AgentRegistry(page.root).get("Night owl")
    assert made is not None
    assert (made.model, made.permission_groups, made.tools) == (None, (), ())
    assert made.system_prompt == "Hoot."
    assert (page.root / "Night owl.md").is_file()


async def test_the_older_tool_profile_gives_way_to_the_groups(page: _Page) -> None:
    path = page.root / "old.md"
    path.write_text("---\nname: old\ntool_profile: full\n---\nDo it.\n")
    assert (await page.agent("old.md"))["groups"] == ["full"]

    assert (await page.save("old.md", groups=[])).status_code == 200

    assert path.read_text() == "---\nname: old\n---\nDo it.\n"


async def test_a_rename_moves_the_file(page: _Page) -> None:
    assert (await page.save("helper.md", name="aide")).status_code == 200

    assert not (page.root / "helper.md").exists()
    assert 'name: "aide"' in (page.root / "aide.md").read_text()


async def test_general_keeps_its_name(page: _Page) -> None:
    (page.root / "general.md").write_text("---\nname: general\n---\nDo it.\n")

    _refused(await page.save("general.md", name="other"), "keeps its name")


@pytest.mark.parametrize(
    "name", ["", "  ", "a/b", "..", ".hidden", "README", "a\nb", "x" * 61]
)
async def test_a_name_that_is_no_file_name_is_refused(page: _Page, name: str) -> None:
    reply = await page.save(name=name)

    assert reply.status_code == 409, reply.text
    assert [f.name for f in page.root.iterdir()] == ["helper.md"]


async def test_a_name_in_use_is_refused(page: _Page) -> None:
    (page.root / "file.md").write_text("---\nname: declared\n---\nDo it.\n")

    _refused(await page.save(name="Helper"), "already")
    _refused(await page.save(name="declared"), "already")
    _refused(await page.save(name="file"), "already")
    _refused(await page.save("helper.md", name="declared"), "already")
    assert (page.root / "helper.md").read_text() == HELPER


async def test_unknown_choices_and_long_instructions_are_refused(page: _Page) -> None:
    _refused(await page.save("helper.md", groups=["nope"]), "nope")
    _refused(await page.save("helper.md", model="Gone"), "no profile")
    _refused(await page.save("helper.md", instructions="x" * 8001), "8000")
    assert (page.root / "helper.md").read_text() == HELPER


async def test_a_file_changed_meanwhile_is_not_overwritten(page: _Page) -> None:
    version = (await page.agent("helper.md"))["version"]
    changed = HELPER.replace("Do it.", "Changed.")
    (page.root / "helper.md").write_text(changed)

    _refused(await page.save("helper.md", version=version), "changed")
    _refused(await page.delete("helper.md", version), "changed")

    assert (page.root / "helper.md").read_text() == changed


async def test_delete_removes_the_file(page: _Page) -> None:
    version = (await page.agent("helper.md"))["version"]

    assert (await page.delete("helper.md", version)).status_code == 200

    assert list(page.root.iterdir()) == []
    _refused(await page.delete("helper.md", version), "gone")
    _refused(await page.delete("../agents", ""), "gone")


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("no frontmatter", "frontmatter"),
        ("---\nname: bad\ntools: 3\n---\nx\n", "tools must be a list"),
        ("---\nname: bad\npermission_groups: [nope]\n---\nx\n", "nope"),
        ("---\nname: helper\n---\nx\n", "already"),
    ],
)
async def test_a_file_with_an_error_is_listed_and_fixed_as_text(
    page: _Page, text: str, error: str
) -> None:
    (page.root / "z.md").write_text(text)
    bad = await page.agent("z.md")
    assert error in bad["problem"]
    assert bad["text"] == text
    body = {"file": "z.md", "version": bad["version"]}

    still = await page.client.post("/agents/save", json={**body, "text": text})
    fixed = "---\nname: z\n---\nFine.\n"
    done = await page.client.post("/agents/save", json={**body, "text": fixed})

    _refused(still, error)
    assert done.status_code == 200, done.text
    assert (page.root / "z.md").read_text() == fixed
    assert (await page.agent("z.md"))["problem"] == ""


async def test_a_link_is_listed_but_never_written_through(
    page: _Page, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.write_text(HELPER)
    (page.root / "linked.md").symlink_to(secret)
    linked = await page.agent("linked.md")
    assert linked["locked"]
    assert "Do it." not in str(linked)

    reply = await page.client.post(
        "/agents/save", json={"file": "linked.md", "version": "", "text": "x"}
    )
    gone = await page.delete("linked.md", linked["version"])

    _refused(reply, "link")
    assert gone.status_code == 200
    assert secret.read_text() == HELPER


async def test_the_order_of_the_groups_is_not_a_change(page: _Page) -> None:
    text = (
        "---\nname: two\npermission_groups:\n  # notes first\n  - diary\n"
        "  - full\n---\nDo it.\n"
    )
    (page.root / "two.md").write_text(text)

    reply = await page.save("two.md", groups=["full", "diary"])

    assert reply.status_code == 200, reply.text
    assert (page.root / "two.md").read_text() == text


async def test_a_save_keeps_the_comments_beside_a_replaced_value(page: _Page) -> None:
    path = page.root / "noted.md"
    path.write_text(
        "---\nname: noted\ndescription: |  # who\n  First\n  Second\n"
        "permission_groups:\n  # notes first\n  - diary  # safe\n"
        'model: ""  # none yet\n---\nDo it.\n'
    )

    reply = await page.save("noted.md", description="x", groups=["full"], model="Deep")

    assert reply.status_code == 200, reply.text
    saved = path.read_text()
    for comment in ("# who", "# notes first", "# safe", "# none yet"):
        assert comment in saved


@pytest.mark.parametrize("field", ["name", "description"])
async def test_a_value_that_would_end_the_frontmatter_is_refused(
    page: _Page, field: str
) -> None:
    new = {"name": "owl", "instructions": "Hoot.", field: "a --- b"}

    _refused(await page.save(**new), "can't hold ---")

    assert [f.name for f in page.root.iterdir()] == ["helper.md"]
