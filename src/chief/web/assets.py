"""The web UI's static files: the JS, CSS and HTML under ``web/static/``.

``/app.js`` is the script files joined in ``SCRIPT_PARTS`` order into one global
scope, and ``/app.css`` is the three stylesheets joined. The ``*_pure.js`` files
and ``send_pending.js`` / ``send_keys.js`` hold DOM-free functions so the tests
can run them under node on their own.
"""

from importlib import resources

SCRIPT_PARTS = (
    "buffers_pure.js",
    "main.js",  # core helpers, header, slash-command completion, boot
    "buffers.js",  # the chat sidebar: list, delete, new chat, drawer
    "status_icon.js",  # each chat's round icon and the status ring around it
    "squads.js",  # the sidebar's menus, squad requests and squad dialogs
    "arrange_pure.js",  # what dropping a sidebar row somewhere does
    "arrange.js",  # moving a row: by mouse, finger or keyboard, and its undo
    "send_pending.js",
    "send_keys.js",
    "send.js",  # sending: the queued/interrupt pending list and keybinds
    "policy.js",  # the open chat's stream policy, in its settings panel
    "proxy.js",  # that panel's choice of who speaks to the owner for the chat
    "settings_pure.js",
    "stream_pure.js",
    "stream.js",  # the SSE stream client, kept in step with history
    "older.js",  # the folded rows above the transcript, loaded a step at a time
    "pointer.js",  # the ripple and magnet hover effects
    "tools_pure.js",
    "tools.js",  # expandable steps and approval cards
    "tabs.js",  # tabs: the squad page's row and the settings page's menu
    "squad_page_pure.js",  # the squad page's task references and task edits
    "squad_mentions.js",  # its message box: "@" names, and whom a message will wake
    "squad_page.js",  # the squad page: one squad's members, settings and refreshes
    "squad_page_tasks.js",  # its task columns and task dialog
    "squad_page_board.js",  # its group chat, and the "#N" links to tasks
    "permission_groups_pure.js",  # what a group offers, in ticks and in a sentence
    "permission_groups.js",  # the settings page and its permission groups
    "chat_panel_pure.js",  # how a chat's groups rank, and what they add up to
    "chat_panel.js",  # the open chat's settings panel, and the rank in the header
    "chat_panel_groups.js",  # its permission groups: the chips and the search to add
    "chat_panel_tools.js",  # its second level: each tool On, Ask or Off
    "classifiers.js",  # the settings page's classifiers: the list and each page
    "classifiers_own.js",  # the owner's own classifiers: new, fields, delete, watch
    "runs_pure.js",  # what a chat's settings say about its model and effort
    "composer_pure.js",  # what the message box and the line above it say
    "accessibility.js",  # the settings page's motion and colour choices
    "profiles_pure.js",  # what the settings page's Profiles section says
    "profiles.js",  # that section: its table and the open profile
    "agents.js",  # the settings page's agents: the list and the editor
    "prompt_files.js",  # the settings page's Soul and global Instructions
    "composer.js",  # the chat's model, effort and room, at the message box
    "subagents.js",  # the line of subagents above it, and its list
    "markdown.js",  # the markdown renderer
)


def read(name: str) -> str:
    """Return one static file's text.

    Args:
        name: File name under ``web/static/``.

    Returns:
        The file's contents.
    """
    return read_bytes(name).decode()


def read_bytes(name: str) -> bytes:
    """Return one static file's raw bytes (fonts).

    Args:
        name: File name under ``web/static/``.

    Returns:
        The file's contents.
    """
    return (resources.files("chief.web") / "static" / name).read_bytes()


SCRIPT = "".join(read(name) for name in SCRIPT_PARTS)
STYLES = read("app.css") + read("chat.css") + read("composer.css")
LOGIN_PAGE = read("login.html")
CHAT_PAGE = read("chat.html")
THEME_SCRIPT = read("theme.js")
# Lato, under the SIL Open Font License (its notice is in each file's metadata);
# served from here so opening the page contacts nobody else.
FONTS = {name: read_bytes(name) for name in ("lato-regular.woff2", "lato-bold.woff2")}
