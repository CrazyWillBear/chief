"""Routes behind the squad page: one squad as JSON, and the changes the page makes.

Each change is the call the ``/squad`` command makes, so the page and the command
refuse the same things. A refusal is the service's own text, shown as a 409.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from chief.adapters.base import SYSTEM
from chief.agent.manager import SessionManager
from chief.approvals import ApprovalBroker
from chief.card_frame import card_frame
from chief.peers.envelope import body_of
from chief.peers.router import PeerRouter
from chief.persistence.models import DirectRow, SquadPostRow
from chief.persistence.session_files import read_instructions
from chief.persistence.squads import Squad
from chief.persistence.tasks import SquadTask
from chief.session_status import SessionStatuses
from chief.squads.board import Board
from chief.squads.instructions import squad_instructions_file
from chief.squads.report import roles
from chief.squads.roster import find
from chief.squads.service import SquadService
from chief.squads.spend_command import limit_command
from chief.squads.stopping import SquadStops
from chief.squads.task_notes import author_label
from chief.squads.task_rules import TaskChange, unfinished
from chief.squads.task_tool import names, numbers, task_number
from chief.squads.tasks import TaskBoard
from chief.squads.text import SquadError, repo_text, short_name
from chief.web.squad_routes import Body, answering, refusing, text_of

_POSTS_DEFAULT = 50
_POSTS_MAX = 1000


def build_squad_page_routes(
    squads: SquadService,
    board: Board,
    tasks: TaskBoard,
    stops: SquadStops,
    manager: SessionManager,
    statuses: SessionStatuses,
    router: PeerRouter,
    approvals: ApprovalBroker,
) -> list[Route]:
    """Build the squad page's read and the changes it makes.

    Args:
        squads: Holds the squads, their tasks, repos and proxies.
        board: Reads each squad's group chat and posts the owner's words to it.
        tasks: Creates and changes each squad's tasks.
        stops: Stops, resumes and limits each squad's spend.
        manager: Supplies each session's last error, and the posts it has read.
        statuses: Gives each session's status, as the sidebar shows it.
        router: Lists the paused pairs and resumes one.
        approvals: The open cards; the page shows those the owner is asked.

    Returns:
        The ``/squads/page`` read, and the ``/squads`` posts that change a squad.
    """

    async def view(squad: Squad, limit: int) -> dict[str, Any]:
        rows, older = await board.recent(squad.id, limit)
        direct, direct_older = await router.direct_log(squad.key, limit)
        spend = await stops.spend(squad)
        outside = await stops.outside_spend(squad)
        found = await squads.tasks(squad)
        by_number = {task.number: task for task in found}
        inside = {squad.leader, *squad.members}
        working = await _answering(squad, rows, squads, manager)
        errors = {row["thread"]: row["error"] for row in await manager.list_sessions()}
        now = await statuses.listing({key: errors.get(key) for key in inside})
        held = (await router.wake_limit.waiting()).get(squad.leader, [])
        instructions, instructions_problem = read_instructions(
            squad_instructions_file(squad.key)
        )
        groups = _permission_groups(squad, squads.group_names())
        return {
            "name": squad.name,
            "leader": squad.leader,
            "stopped": squad.stopped,
            "members_talk": squad.members_talk,
            "permission_groups": groups,
            "outside": any([await squads.outside(key) for key in squad.members]),
            "repo": squad.repo,
            "landing": squad.landing,
            "instructions": instructions,
            "instructions_problem": instructions_problem,
            "limit": squad.limit_usd,
            "spent": spend.spent,
            "uncosted": spend.uncosted,
            "outside_spent": outside.spent,
            "outside_uncosted": outside.uncosted,
            "mail_waiting": [short_name(author) for author in held],
            "proxy": await squads.proxy_of(squad.leader),
            "members": [
                {
                    "thread": thread,
                    "name": short_name(thread),
                    "role": role,
                    "status": now[thread][0],
                    "reason": now[thread][1],
                }
                for thread, role in roles(squad)
            ],
            "paused": [
                pair for pair in router.paused_pairs() if inside.issuperset(pair)
            ],
            "cards": [
                card_frame(card)
                for card in approvals.open_cards()
                if not card.held and card.thread_key in inside
            ],
            "tasks": [_task(squad, task, by_number) for task in found],
            "posts": [_post(row, working[row.key]) for row in rows],
            "direct": [_direct(row) for row in direct],
            # At the cap the page can ask for no more, whatever is left.
            "older": older and limit < _POSTS_MAX,
            "direct_older": direct_older and limit < _POSTS_MAX,
            "finished": [
                done.thread_key
                for done in await squads.finished_sessions()
                if done.squad_key == squad.key
            ],
        }

    async def page(request: Request) -> Response:
        squad = find(await squads.all(), request.query_params.get("squad", ""))
        limit = _posts_limit(request.query_params.get("posts", ""))
        return JSONResponse(await view(squad, limit))

    async def post(body: Body) -> str:
        return await board.post_as_owner(text_of(body, "squad"), text_of(body, "text"))

    async def read(body: Body) -> None:
        await board.read_by_owner(text_of(body, "squad"), text_of(body, "post"))

    async def save_task(body: Body) -> str:
        change = TaskChange(
            name=_field(body, "name"),
            description=_field(body, "description"),
            status=_field(body, "status"),
            note=_field(body, "note"),
            depends_on=numbers(body.get("depends_on")),
            assignees=names(body.get("assignees")),
        )
        squad, number = text_of(body, "squad"), task_number(body.get("number"))
        if number is None:
            return await tasks.create(None, change, squad)
        return await tasks.update(None, number, change, squad)

    async def repo(body: Body) -> str:
        squad = await squads.set_repo(
            text_of(body, "squad"),
            text_of(body, "path") or None,
            _field(body, "landing"),  # an empty note clears the one it has
        )
        return repo_text(squad)

    async def members_talk(body: Body) -> None:
        talk = body.get("talk")
        if not isinstance(talk, bool):  # never guess: off drops what is unread
            raise SquadError("say whether members can talk: true or false")
        await squads.set_members_talk(text_of(body, "squad"), talk)

    async def permission_groups(body: Body) -> None:
        names = body.get("groups")
        # Never guess: a missing list would clear the groups a squad gives its members.
        if not isinstance(names, list) or not all(
            isinstance(name, str) and name for name in names
        ):
            raise SquadError("give the permission groups as a list of names")
        await squads.set_permission_groups(text_of(body, "squad"), names)

    async def instructions(body: Body) -> None:
        text, before = body.get("text"), body.get("before")
        # Never guess: a missing one would clear the file, or overwrite it unseen.
        if not isinstance(text, str) or not isinstance(before, str):
            raise SquadError("give the instructions, and those they replace, as text")
        await squads.set_instructions(text_of(body, "squad"), text, before)

    async def limit(body: Body) -> str:
        value = text_of(body, "limit") or "off"
        return await limit_command(stops, text_of(body, "squad"), value, "")

    async def stop(body: Body) -> None:
        await stops.stop(text_of(body, "squad"), "")  # a named squad needs no thread

    async def resume(body: Body) -> None:
        await stops.resume(text_of(body, "squad"), "")

    async def resume_pair(body: Body) -> str:
        return await router.resume(text_of(body, "a"), text_of(body, "b"))

    return [
        Route("/squads/page", refusing(page), methods=["GET"]),
        Route("/squads/post", answering(post), methods=["POST"]),
        Route("/squads/read", answering(read), methods=["POST"]),
        Route("/squads/tasks", answering(save_task), methods=["POST"]),
        Route("/squads/repo", answering(repo), methods=["POST"]),
        Route("/squads/instructions", answering(instructions), methods=["POST"]),
        Route("/squads/limit", answering(limit), methods=["POST"]),
        Route("/squads/members-talk", answering(members_talk), methods=["POST"]),
        Route(
            "/squads/permission-groups", answering(permission_groups), methods=["POST"]
        ),
        Route("/squads/stop", answering(stop), methods=["POST"]),
        Route("/squads/resume", answering(resume), methods=["POST"]),
        Route("/squads/resume-pair", answering(resume_pair), methods=["POST"]),
    ]


def _permission_groups(squad: Squad, known: Sequence[str]) -> list[dict[str, Any]]:
    """Each permission group the page shows: the known ones and the squad's own.

    A group the squad gives that is no longer known is shown as missing, and it
    refuses a new member until the owner unticks it.
    """
    return [
        {
            "name": name,
            "chosen": name in squad.permission_groups,
            "missing": name not in known,
        }
        for name in sorted({*known, *squad.permission_groups})
    ]


def _posts_limit(text: str) -> int:
    """How many posts a page shows: its count, from 1 to the most; else the default."""
    try:
        return min(max(int(text), 1), _POSTS_MAX)
    except ValueError:
        return _POSTS_DEFAULT


def _field(body: Body, key: str) -> str | None:
    """A string field of a JSON body; None when absent, so the field stays as it is."""
    value = body.get(key)
    return None if value is None else str(value)


def _task(
    squad: Squad, task: SquadTask, by_number: Mapping[int, SquadTask]
) -> dict[str, Any]:
    return {
        "number": task.number,
        "name": task.name,
        "description": task.description,
        "status": task.status,
        "result": task.result,
        "notes": [
            {
                "author": author_label(squad, None, note.author),
                "at": note.at,
                "text": note.text,
            }
            for note in task.notes
        ],
        "assignees": [short_name(key) for key in task.assignees],
        "depends_on": list(task.depends_on),
        "waits_on": unfinished(by_number, task.depends_on) if task.open else [],
    }


async def _answering(
    squad: Squad,
    newest: Sequence[SquadPostRow],
    squads: SquadService,
    manager: SessionManager,
) -> defaultdict[str, list[str]]:
    """Name, per post id, the sessions it woke that are working on an answer.

    Those are the ones whose running turn has read it and that have not posted since.
    """
    # Only right because these are the newest: a later post can't be missing.
    last_post = {row.author: row.id for row in newest}
    names = defaultdict(list)
    for thread, _ in roles(squad):
        session = manager.peek(thread)
        read = session.mail_read if session is not None else frozenset()
        since = last_post.get(thread, 0)
        open_posts = [row.key for row in newest if row.key in read and row.id > since]
        for key in await squads.woken_by(thread, open_posts):
            names[key].append(short_name(thread))
    return names


def _direct(row: DirectRow) -> dict[str, Any]:
    return {"at": row.created_at, "from": row.sender, "text": row.text} | row.recipients


def _post(row: SquadPostRow, answering: list[str]) -> dict[str, Any]:
    return {
        "id": row.key,
        "author": short_name(row.author) if row.author else "the owner",
        "owner": row.author is None,  # a session may be called "the owner" too
        "at": row.created_at,
        "text": body_of(row.text, untrusted=row.label == SYSTEM),
        "answering": answering,
    }
