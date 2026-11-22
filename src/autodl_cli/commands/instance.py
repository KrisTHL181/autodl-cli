"""``autodl instance`` — instance lifecycle commands.

``list`` is implemented against ``POST /api/v1/instance``; its ``--query``
filter is applied locally because the API has no keyword field. ``detail``
reads one instance's configuration snapshot from
``GET /api/v1/instance/snapshot``. ``create`` posts the web console's
pay-as-you-go order body to ``POST /api/v1/order/instance/create/payg`` and
can resolve a machine from ``--region``/``--gpu`` first. ``clone`` inherits the
source instance's image and GPU count and posts
``POST /api/v1/order/instance/clone/payg``, resolving the target machine the
same way. ``power-on`` and
``power-off`` (also registered as ``shutdown``) post to
``POST /api/v1/instance/power_on`` and ``POST /api/v1/instance/power_off``,
which report success with a null ``data`` payload; ``power-on --non-gpu``
starts the instance in CPU-only mode. ``reset`` posts to
``POST /api/v1/instance/init``, rebuilding the system disk while keeping the
data disk, and asks for confirmation. ``change-image`` posts to
``POST /api/v1/instance/change_image`` to rebuild the system disk from another
base image, and asks for confirmation too. ``rename`` sends a
``PUT /api/v1/instance/name`` to set the instance name and does not prompt for
confirmation. ``release`` posts to
``POST /api/v1/instance/release`` and asks for confirmation because it deletes
the instance and its data disk. ``save-image`` posts to
``POST /api/v1/instance/image/save``. ``schedule-shutdown`` and
``cancel-shutdown`` post to ``POST /api/v1/instance/timed/shutdown`` to set,
modify, or clear an automatic shutdown time. ``wait`` polls the instance list
until a target status is reached, and ``power-on``, ``create``, ``clone``, and
``save-image`` can wait the same way behind ``--wait``. ``ssh`` resolves a
target instance, checks that it is running, and replaces the process with an
interactive ssh session — or, under MCP or with ``--print``, prints the command
instead; ``ssh-config`` renders ``Host`` blocks for one or more
instances and can update a managed marker region in ``~/.ssh/config``.
"""

from __future__ import annotations

import os
import re
import shlex
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import click

from autodl_cli import output
from autodl_cli.commands._helpers import build_client, is_mcp_invocation, require_token
from autodl_cli.config import load_config
from autodl_cli.errors import AutoDLError
from autodl_cli.handlers import image as image_handler
from autodl_cli.handlers import instance as instance_handler

#: Accepted ``--at`` shape: date, ``T``/space, time, optional seconds and offset.
_AT_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})?$")

#: Accepted ``--in`` shape: one or more ``d``/``h``/``m``/``s`` components.
_DURATION_PATTERN = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")

#: Markers delimiting the managed region in an ssh_config file.
SSH_CONFIG_BEGIN = "# >>> autodl-cli managed block >>>"
SSH_CONFIG_END = "# <<< autodl-cli managed block <<<"

#: Default prefix for generated ``Host`` aliases.
DEFAULT_SSH_ALIAS_PREFIX = "autodl"

#: Maximum length of the name-derived part of a ``Host`` alias.
SSH_ALIAS_SLUG_LIMIT = 40


def _now_beijing() -> datetime:
    """Return the current time in Beijing time (UTC+8).

    :returns: A timezone-aware datetime using the fixed UTC+8 offset.
    """
    return datetime.now(instance_handler.SHUTDOWN_TIMEZONE)


def _parse_at(text: str) -> datetime:
    """Parse an absolute shutdown time into Beijing time.

    Accepts ``YYYY-MM-DD HH:MM`` and ``YYYY-MM-DDTHH:MM``, optionally with
    seconds and a UTC offset such as ``+08:00`` or ``Z``. A naive value is
    interpreted as Beijing time; an aware value is converted to UTC+8.

    :param text: The ``--at`` option value.
    :returns: A timezone-aware datetime in UTC+8.
    :raises ValueError: When the text is not a supported timestamp.
    """
    value = text.strip()
    if not _AT_PATTERN.match(value):
        raise ValueError(f"Invalid --at value {text!r}; use 'YYYY-MM-DD HH:MM'.")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=instance_handler.SHUTDOWN_TIMEZONE)
    return parsed.astimezone(instance_handler.SHUTDOWN_TIMEZONE)


def _parse_duration(text: str) -> timedelta:
    """Parse a duration such as ``30m``, ``4h``, or ``1d2h``.

    Units are ``d``, ``h``, ``m``, and optionally ``s``. Seconds are rounded up
    to the next whole minute so the scheduled time keeps minute precision.

    :param text: The ``--in`` option value.
    :returns: A positive timedelta with whole-minute precision.
    :raises ValueError: When the text is unsupported or not positive.
    """
    value = text.strip().lower()
    match = _DURATION_PATTERN.match(value)
    if not match or not any(match.groups()):
        raise ValueError(f"Invalid --in value {text!r}; use durations like 30m, 4h, or 1d2h.")
    days, hours, minutes, seconds = (int(part) if part else 0 for part in match.groups())
    total_seconds = days * 86400 + hours * 3600 + minutes * 60 + seconds
    if total_seconds <= 0:
        raise ValueError("--in must be positive")
    return timedelta(minutes=(total_seconds + 59) // 60)


def _resolve_wait_options(
    wait_for: bool,
    interval: float | None,
    timeout: float | None,
    retry: int | None,
) -> tuple[float, float, int] | None:
    """Validate the shared ``--wait`` tuning options.

    The three tuning options only make sense together with ``--wait``; using
    any of them alone is a usage error. When waiting, ``None`` falls back to
    the shared defaults of 10 seconds, no timeout, and no retries.

    :param wait_for: Whether ``--wait`` was passed.
    :param interval: ``--interval`` value, or ``None`` when not passed.
    :param timeout: ``--timeout`` value, or ``None`` when not passed.
    :param retry: ``--retry`` value, or ``None`` when not passed.
    :returns: The resolved ``(interval, timeout, retry)`` triple when waiting,
        or ``None`` when ``--wait`` was not passed.
    :raises click.UsageError: When a tuning option is used without ``--wait``.
    """
    if not wait_for:
        if interval is not None or timeout is not None or retry is not None:
            raise click.UsageError("--interval/--timeout/--retry require --wait.")
        return None
    return (
        10.0 if interval is None else interval,
        0.0 if timeout is None else timeout,
        0 if retry is None else retry,
    )


def _render_wait_event(event: dict[str, object]) -> None:
    """Render one progress event from a handler wait loop.

    :param event: Event mapping emitted by
        :func:`autodl_cli.handlers.instance.wait_for_instance` or
        :func:`autodl_cli.handlers.image.wait_for_private_image`.
    """
    kind = event.get("event")
    if kind == "instance_status":
        status = event.get("status")
        if status == "not found":
            output.info("Instance status: not visible yet.")
        else:
            output.info(f"Instance status: {status}.")
        return
    if kind == "image_status":
        name = event.get("name", "")
        status = event.get("status")
        line = f"Image {name!r} status: {status}."
        progress = event.get("progress")
        if isinstance(progress, dict):
            percent = progress.get("progress")
            if isinstance(percent, int) and not isinstance(percent, bool):
                line = f"Image {name!r} status: {status} ({percent}%)."
        output.info(line)
        return
    if kind == "poll_failed":
        output.warning(
            f"Poll failed: {event.get('error', '')}; retrying ({event.get('retries', '')}/{event.get('limit', '')})."
        )
        return
    if kind == "running":
        output.success(f"Instance {event.get('instance_uuid', '')} is running.")
        return
    if kind == "shutdown":
        output.success(f"Instance {event.get('instance_uuid', '')} is shut down.")
        return
    if kind == "released":
        output.success(f"Instance {event.get('instance_uuid', '')} is released.")
        return
    if kind == "finished":
        output.success(f"Image {event.get('name', '')!r} finished saving (ID {event.get('image_id', '')}).")


def _instance_label(instance: dict[str, object]) -> str:
    """Format an instance as ``uuid (name) [status]`` for candidate listings.

    :param instance: One instance mapping from the list endpoint.
    :returns: The identifier, with the name and status omitted when missing.
    """
    uuid = instance.get("uuid")
    label = uuid if isinstance(uuid, str) and uuid else "<unknown>"
    name = instance.get("name")
    if isinstance(name, str) and name:
        label = f"{label} ({name})"
    status = instance.get("status")
    if isinstance(status, str) and status:
        label = f"{label} [{status}]"
    return label


def _instance_matches(instance: dict[str, object], needle: str) -> bool:
    """Check whether the UUID or name contains a case-folded substring.

    :param instance: One instance mapping from the list endpoint.
    :param needle: Case-folded search text.
    :returns: Whether either identifier field contains the text.
    """
    for field in ("uuid", "name"):
        value = instance.get(field)
        if isinstance(value, str) and needle in value.casefold():
            return True
    return False


def _raise_ambiguous(target: str, matches: list[dict[str, object]]) -> None:
    """Fail with a candidate list for an ambiguous target.

    :param target: The user-supplied target text.
    :param matches: Every instance the target matched.
    :raises click.ClickException: Always, listing the candidates.
    """
    candidates = "\n".join(f"  {_instance_label(instance)}" for instance in matches)
    raise click.ClickException(f"TARGET {target!r} is ambiguous; matches:\n{candidates}")


def _resolve_instance(instances: list[dict[str, object]], target: str) -> dict[str, object]:
    """Resolve a target to one instance.

    The target is matched by exact UUID first, then by exact name, and finally
    as a unique case-insensitive substring of either field.

    :param instances: Every instance returned by the list endpoint.
    :param target: UUID, name, or unique substring chosen by the user.
    :returns: The matching instance mapping.
    :raises click.ClickException: When the target is blank, matches nothing, or
        matches more than one instance.
    """
    query = target.strip()
    if not query:
        raise click.ClickException("TARGET must not be empty.")

    for field in ("uuid", "name"):
        exact = [
            instance for instance in instances if isinstance(instance.get(field), str) and instance.get(field) == query
        ]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            _raise_ambiguous(query, exact)

    needle = query.casefold()
    matches = [instance for instance in instances if _instance_matches(instance, needle)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise click.ClickException(f"No instance matches TARGET {query!r}.")
    _raise_ambiguous(query, matches)


def _require_running(instance: dict[str, object]) -> None:
    """Ensure an instance reports the exact ``running`` status.

    :param instance: The resolved instance mapping.
    :raises click.ClickException: When the instance is in any other status,
        naming that status and the power-on command.
    """
    status = instance.get("status")
    if status == "running":
        return
    uuid = instance.get("uuid")
    uuid_text = uuid if isinstance(uuid, str) and uuid else "<unknown>"
    actual = status if isinstance(status, str) and status else "unknown"
    raise click.ClickException(
        f"Instance {uuid_text} is not running (status: {actual!r}). "
        f"Start it with `autodl instance power-on {uuid_text}`."
    )


def _ssh_argv(
    connection: dict[str, object],
    ssh_options: tuple[str, ...],
    identity: Path | None,
    remote_command: str | None,
) -> list[str]:
    """Build the ssh argument vector.

    :param connection: Parsed connection mapping from
        :func:`autodl_cli.handlers.instance.ssh_connection`.
    :param ssh_options: Extra ``-o`` options, in the order given.
    :param identity: Private-key path from ``--identity``, or ``None``.
    :param remote_command: Remote command from ``--command``, or ``None``.
    :returns: The argv list passed to ssh.
    """
    host = str(connection["host"])
    user = str(connection["user"])
    port = str(connection["port"])
    return [
        "ssh",
        *ssh_options,
        "-p",
        port,
        *(["-i", str(identity)] if identity is not None else []),
        f"{user}@{host}",
        *([remote_command] if remote_command else []),
    ]


def _alias_slug(instance: dict[str, object]) -> str:
    """Derive a filesystem-safe slug for an instance's ``Host`` alias.

    The name is used when set, otherwise ``uuid-<first eight characters>``.
    Characters outside ``[A-Za-z0-9._-]`` collapse to ``-``, leading and
    trailing hyphens are stripped, and the result is capped at
    :data:`SSH_ALIAS_SLUG_LIMIT` characters.

    :param instance: One instance mapping from the list endpoint.
    :returns: The sanitised slug, never empty.
    """
    uuid = instance.get("uuid")
    uuid_text = uuid if isinstance(uuid, str) else ""
    name = instance.get("name")
    base = name.strip() if isinstance(name, str) and name.strip() else f"uuid-{uuid_text[:8]}"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")[:SSH_ALIAS_SLUG_LIMIT]
    if not slug:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", f"uuid-{uuid_text[:8]}").strip("-")
    return slug or "instance"


def _unique_alias(prefix: str, slug: str, uuid: str, used: set[str]) -> str:
    """Pick an unused ``Host`` alias.

    The name-derived alias is preferred. A collision appends the first eight
    UUID characters; a second collision uses the full UUID.

    :param prefix: Alias prefix, conventionally ``autodl``.
    :param slug: Sanitised name-derived slug.
    :param uuid: Instance UUID.
    :param used: Aliases already assigned; updated in place.
    :returns: An alias that was not already used.
    """
    candidates = (
        f"{prefix}-{slug}",
        f"{prefix}-{slug}-{uuid[:8]}",
        f"{prefix}-{uuid}",
    )
    for candidate in candidates:
        if candidate not in used:
            used.add(candidate)
            return candidate

    index = 2
    while f"{candidates[-1]}-{index}" in used:
        index += 1
    alias = f"{candidates[-1]}-{index}"
    used.add(alias)
    return alias


def _build_ssh_config_entries(
    instances: list[dict[str, object]],
    targets: tuple[str, ...],
    prefix: str,
) -> list[dict[str, object]]:
    """Build the JSON/config record for each selected instance.

    Without ``targets`` every instance whose ``ssh_command`` parses is used and
    unparseable ones are skipped. With ``targets`` each target is resolved and
    an unparseable one is an error.

    :param instances: Every instance returned by the list endpoint.
    :param targets: User-supplied targets; empty means every instance.
    :param prefix: Alias prefix.
    :returns: One mapping with ``uuid``, ``name``, ``alias``, ``host``,
        ``port``, ``user``, and ``status`` per selected instance.
    :raises click.ClickException: When a named target cannot be resolved or
        has no usable ``ssh_command``.
    """
    if targets:
        selected: list[dict[str, object]] = []
        seen: set[str] = set()
        for target in targets:
            instance = _resolve_instance(instances, target)
            uuid = instance.get("uuid")
            key = uuid if isinstance(uuid, str) and uuid else _instance_label(instance)
            if key in seen:
                continue
            seen.add(key)
            if instance_handler.ssh_connection(instance) is None:
                raise click.ClickException(f"Instance {_instance_label(instance)} has no usable ssh_command.")
            selected.append(instance)
    else:
        selected = [instance for instance in instances if instance_handler.ssh_connection(instance) is not None]

    used: set[str] = set()
    entries: list[dict[str, object]] = []
    for instance in selected:
        connection = instance_handler.ssh_connection(instance)
        if connection is None:
            continue
        uuid = instance.get("uuid")
        uuid_text = uuid if isinstance(uuid, str) else ""
        name = instance.get("name")
        name_text = name if isinstance(name, str) else ""
        status = instance.get("status")
        status_text = status if isinstance(status, str) and status else "unknown"
        entries.append(
            {
                "uuid": uuid_text,
                "name": name_text,
                "alias": _unique_alias(prefix, _alias_slug(instance), uuid_text, used),
                "host": str(connection["host"]),
                "port": connection["port"],
                "user": str(connection["user"]),
                "status": status_text,
            }
        )
    return entries


def _format_ssh_config_blocks(entries: list[dict[str, object]]) -> str:
    """Render entries as one marker-delimited managed region.

    Each instance contributes a ``Host`` stanza; stanzas are sorted by alias
    and separated by one blank line, and the whole region is wrapped in the
    begin/end markers.

    :param entries: Records from :func:`_build_ssh_config_entries`.
    :returns: The managed-block text, without a trailing newline, or an empty
        string when there are no entries.
    """
    if not entries:
        return ""

    stanzas: list[str] = []
    for entry in sorted(entries, key=lambda item: str(item["alias"])):
        stanzas.append(
            "\n".join(
                (
                    f"Host {entry['alias']}",
                    f"    HostName {entry['host']}",
                    f"    Port {entry['port']}",
                    f"    User {entry['user']}",
                    f"    # instance: {entry['uuid']} {entry['status']}",
                )
            )
        )
    return "\n\n".join((SSH_CONFIG_BEGIN, "\n\n".join(stanzas), SSH_CONFIG_END))


def _write_ssh_config(path: Path, block_text: str) -> None:
    """Write or update the managed block in an ssh_config file.

    When the first begin and end markers are present, only the text between
    them (inclusive) is replaced, so anything outside the managed region is
    preserved byte for byte. Otherwise the block is appended after the existing
    content, with trailing newlines normalised.

    :param path: Destination ssh_config file.
    :param block_text: New managed-block text.
    :raises click.ClickException: When the parent directory is missing or the
        file cannot be read or written.
    """
    parent = path.parent
    if not parent.is_dir():
        raise click.ClickException(f"Directory {parent} does not exist.")

    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError as exc:
        raise click.ClickException(f"Could not read {path}: {exc}") from exc

    begin = existing.find(SSH_CONFIG_BEGIN)
    end = existing.find(SSH_CONFIG_END, begin + len(SSH_CONFIG_BEGIN)) if begin >= 0 else -1
    if begin >= 0 and end >= 0:
        end += len(SSH_CONFIG_END)
        content = existing[:begin] + block_text + existing[end:]
    elif not existing:
        content = f"{block_text}\n"
    else:
        content = existing.rstrip("\n") + "\n\n" + block_text + "\n"

    temp_name: str | None = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
        temp_name = None
    except OSError as exc:
        raise click.ClickException(f"Could not write {path}: {exc}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


@click.group(help="Manage AutoDL container instances.")
def instance() -> None:
    """Manage AutoDL container instances."""


@instance.command("list", help="List every instance on the account.")
@click.option(
    "--status",
    "statuses",
    multiple=True,
    metavar="STATUS",
    help="Only instances in this status (repeatable).",
)
@click.option(
    "--charge-type",
    "charge_types",
    multiple=True,
    metavar="TYPE",
    help="Only instances with this billing mode (repeatable).",
)
@click.option("--sub-name", default="", help="Only instances whose sub-user name matches this value.")
@click.option("--unbind-sub-user", is_flag=True, help="Only instances with no bound sub-user.")
@click.option(
    "--query",
    "-q",
    default="",
    metavar="TEXT",
    help="Only instances whose UUID, name, region, machine alias, or GPU name contains this text.",
)
@click.option(
    "--page-size",
    default=instance_handler.DEFAULT_PAGE_SIZE,
    show_default=True,
    type=click.IntRange(min=1, max=100),
    help="Instances requested per API call.",
)
@click.pass_context
def list_command(
    ctx: click.Context,
    statuses: tuple[str, ...],
    charge_types: tuple[str, ...],
    sub_name: str,
    unbind_sub_user: bool,
    query: str,
    page_size: int,
) -> None:
    """List every instance on the account.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param statuses: Status values to filter by; empty means no filter.
    :param charge_types: Billing modes to filter by; empty means no filter.
    :param sub_name: Sub-user name filter.
    :param unbind_sub_user: Whether to keep only instances with no bound
        sub-user.
    :param query: Free-text filter applied locally; empty means no filter.
    :param page_size: Instances requested per API call.
    :raises click.ClickException: When no token is configured or the API call
        fails.
    """
    config = load_config()
    token = require_token(config)

    try:
        with build_client(token, config) as client:
            instances = instance_handler.list_instances(
                client,
                page_size=page_size,
                statuses=statuses,
                charge_types=charge_types,
                sub_name=sub_name,
                unbind_sub_user=unbind_sub_user,
                query=query,
            )
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(instances)
        return

    output.render_instances(instances)


@instance.command("detail", help="Show one instance's configuration and machine details.")
@click.argument("instance_uuid")
@click.pass_context
def detail_command(ctx: click.Context, instance_uuid: str) -> None:
    """Show one instance's configuration and machine details.

    The snapshot covers the base image, GPU allocation, host machine, and
    prices. It does not include the live status or SSH command; use
    ``instance list`` for those.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :raises click.ClickException: When no token is configured or the API call
        fails.
    """
    config = load_config()
    token = require_token(config)

    try:
        with build_client(token, config) as client:
            detail = instance_handler.get_instance(client, instance_uuid)
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(detail)
        return

    output.render_instance_detail(detail, instance_uuid=instance_uuid)


@instance.command(
    "ssh",
    help=(
        "Open an SSH session to a running instance; ssh prompts for the password. "
        "Under MCP (AUTODL_MCP=1) the command is printed instead of run."
    ),
)
@click.argument("target")
@click.option(
    "--command",
    "remote_command",
    default=None,
    metavar="TEXT",
    help="Command to run on the remote host instead of an interactive shell.",
)
@click.option(
    "-o",
    "--ssh-option",
    "ssh_options",
    multiple=True,
    metavar="OPTION",
    help="Extra ssh option passed through verbatim (repeatable).",
)
@click.option(
    "-i",
    "--identity",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Private key file to use.",
)
@click.option("--print", "print_only", is_flag=True, help="Print the ssh command instead of running it.")
@click.pass_context
def ssh_command(
    ctx: click.Context,
    target: str,
    remote_command: str | None,
    ssh_options: tuple[str, ...],
    identity: Path | None,
    print_only: bool,
) -> None:
    """Open an SSH session to a running instance.

    TARGET may be an exact UUID, an exact name, or a unique case-insensitive
    substring of either. The instance must report the ``running`` status.
    The AutoDL API exposes no SSH password, so ssh prompts for it interactively.
    ``--print`` shows the command instead of executing it.

    Inside an MCP child invocation (``AUTODL_MCP=1``) the command is always
    printed instead of executed, even without ``--print``: the child has no
    terminal and replacing it with ssh would hang the server.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param target: Instance UUID, name, or unique substring.
    :param remote_command: Command to run remotely instead of a shell.
    :param ssh_options: Extra ``-o`` options, in the order given.
    :param identity: Private-key path from ``--identity``.
    :param print_only: Whether to print the command instead of executing it.
    :raises click.ClickException: When the target cannot be resolved, the
        instance is not running, its ``ssh_command`` cannot be parsed, no token
        is configured, the API call fails, or the ssh executable is missing.
    """
    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))

    try:
        with build_client(token, config) as client:
            instances = instance_handler.list_instances(client)
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    instance = _resolve_instance(instances, target)
    _require_running(instance)
    connection = instance_handler.ssh_connection(instance)
    if connection is None:
        raise click.ClickException(f"Instance {_instance_label(instance)} has no usable ssh_command.")

    argv = _ssh_argv(connection, ssh_options, identity, remote_command)
    print_only = print_only or is_mcp_invocation()

    if as_json:
        name = instance.get("name")
        status = instance.get("status")
        output.render_json(
            {
                "uuid": instance.get("uuid"),
                "name": name if isinstance(name, str) else "",
                "status": status if isinstance(status, str) else "",
                "host": str(connection["host"]),
                "port": connection["port"],
                "user": str(connection["user"]),
                "command": shlex.join(argv),
            }
        )
        return

    if print_only:
        output.render_ssh_invocation(shlex.join(argv))
        return

    try:
        os.execvp(argv[0], argv)
    except (FileNotFoundError, PermissionError) as exc:
        raise click.ClickException(
            "ssh executable not found; install OpenSSH or use --print to show the command."
        ) from exc


@instance.command("ssh-config", help="Print ssh_config entries for instances, or update a config file.")
@click.argument("targets", nargs=-1)
@click.option(
    "--write",
    "write_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    metavar="PATH",
    help="Update the managed block in this ssh_config file instead of printing.",
)
@click.option(
    "--prefix",
    default=DEFAULT_SSH_ALIAS_PREFIX,
    show_default=True,
    help="Prefix for generated Host aliases.",
)
@click.pass_context
def ssh_config_command(
    ctx: click.Context,
    targets: tuple[str, ...],
    write_path: Path | None,
    prefix: str,
) -> None:
    """Render ``Host`` blocks for one or more instances.

    Without TARGETs every instance whose ``ssh_command`` parses is included;
    unparseable entries are skipped. Each named TARGET is resolved like
    ``instance ssh``, and an unparseable one is an error.

    ``--write`` replaces the region between the first managed-block markers in
    PATH, or appends a block when no markers are present. Everything outside
    the markers is preserved, and the file is written atomically with mode
    0600.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param targets: Instance UUIDs, names, or unique substrings.
    :param write_path: ssh_config file to update, or ``None`` to print.
    :param prefix: Prefix for generated Host aliases.
    :raises click.ClickException: When a target cannot be resolved or parsed,
        no token is configured, the API call fails, or the file cannot be read
        or written.
    """
    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))
    alias_prefix = prefix.strip() or DEFAULT_SSH_ALIAS_PREFIX

    try:
        with build_client(token, config) as client:
            instances = instance_handler.list_instances(client)
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    entries = _build_ssh_config_entries(instances, targets, alias_prefix)
    block_text = _format_ssh_config_blocks(entries)

    if write_path is not None:
        _write_ssh_config(write_path, block_text)
        if as_json:
            output.render_json(entries)
            return
        output.success(f"Wrote {len(entries)} instance(s) to {write_path}.")
        return

    if as_json:
        output.render_json(entries)
        return

    if not entries:
        output.info("No instances with a usable ssh_command found.")
        return

    output.render_ssh_config(block_text)


@instance.command("wait", help="Wait for an instance to reach a status.")
@click.argument("instance_uuid")
@click.option(
    "--until",
    type=click.Choice(instance_handler.INSTANCE_WAIT_TARGETS),
    default="running",
    show_default=True,
    help="Status to wait for; released also succeeds when the instance disappears from the list.",
)
@click.option(
    "--interval",
    type=click.FloatRange(min=1),
    default=10,
    show_default=True,
    help="Seconds between status checks.",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0),
    default=0,
    show_default=True,
    help="Give up after this many seconds; 0 waits until interrupted.",
)
@click.option(
    "--retry",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="Retry transient API errors during polling up to this many times; 0 disables retries.",
)
@click.pass_context
def wait_command(
    ctx: click.Context,
    instance_uuid: str,
    until: str,
    interval: float,
    timeout: float,
    retry: int,
) -> None:
    """Wait for an instance to reach a status.

    ``--until running`` accepts the CPU-only (``cpu``) start mode as running.
    ``--timeout 0`` waits until the status is reached or the process is
    interrupted. Transient API errors are retried ``--retry`` times
    consecutively; authentication errors are never retried.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param until: ``running``, ``shutdown``, or ``released``.
    :param interval: Seconds between status checks.
    :param timeout: Maximum seconds to wait; ``0`` waits until interrupted.
    :param retry: Consecutive transient polling errors to retry; ``0``
        disables retries.
    :raises click.ClickException: When an argument is invalid, no token is
        configured, or the API call fails.
    """
    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))

    try:
        with build_client(token, config) as client:
            result = instance_handler.wait_for_instance(
                client,
                instance_uuid,
                until=until,
                interval=interval,
                timeout=timeout,
                retry=retry,
                on_event=None if as_json else _render_wait_event,
            )
    except (ValueError, TimeoutError, AutoDLError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        output.render_json(result)
        return

    output.success(
        f"Instance {result['instance_uuid']} reached status {result['status']!r} after {result['waited_seconds']:g}s."
    )


@instance.command("rename", help="Rename an instance.")
@click.argument("instance_uuid")
@click.argument("new_name")
@click.pass_context
def rename_command(ctx: click.Context, instance_uuid: str, new_name: str) -> None:
    """Rename an instance.

    The new name is set immediately and appears in ``instance list``. The
    command does not ask for confirmation.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param new_name: New instance name.
    :raises click.ClickException: When an argument is blank, no token is
        configured, or the API call fails.
    """
    config = load_config()
    token = require_token(config)

    try:
        with build_client(token, config) as client:
            result = instance_handler.rename_instance(client, instance_uuid, new_name)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Renamed instance {result['instance_uuid']} to {result['instance_name']!r}.")


@instance.command("power-on", help="Power an instance on.")
@click.argument("instance_uuid")
@click.option(
    "--non-gpu",
    is_flag=True,
    help="Start the instance in CPU-only (no-GPU) mode.",
)
@click.option("--wait", "wait_for", is_flag=True, help="Wait until the instance is running.")
@click.option(
    "--interval",
    type=click.FloatRange(min=1),
    default=None,
    show_default=False,
    help="Seconds between status checks when --wait is set (default 10).",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0),
    default=None,
    show_default=False,
    help="Give up after this many seconds when --wait is set (default 0); 0 waits until interrupted.",
)
@click.option(
    "--retry",
    type=click.IntRange(min=0),
    default=None,
    show_default=False,
    help="Retry transient API errors during waiting up to this many times (default 0).",
)
@click.pass_context
def power_on_command(
    ctx: click.Context,
    instance_uuid: str,
    non_gpu: bool,
    wait_for: bool,
    interval: float | None,
    timeout: float | None,
    retry: int | None,
) -> None:
    """Power an instance on, optionally in CPU-only mode.

    AutoDL accepts the request immediately; the instance may take a moment to
    start before it appears as running in ``instance list``. With ``--non-gpu``
    the instance boots without its GPUs, as the web console's no-GPU mode does.
    ``--wait`` blocks until the instance reports running; the CPU-only start
    mode counts as running.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param non_gpu: Start the instance in CPU-only (no-GPU) mode.
    :param wait_for: Whether to wait until the instance is running.
    :param interval: Seconds between status checks when waiting.
    :param timeout: Maximum seconds to wait; ``0`` waits until interrupted.
    :param retry: Consecutive transient polling errors to retry.
    :raises click.UsageError: When a tuning option is used without ``--wait``.
    :raises click.ClickException: When the argument is blank, no token is
        configured, or the API call fails.
    """
    wait_options = _resolve_wait_options(wait_for, interval, timeout, retry)
    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))

    try:
        with build_client(token, config) as client:
            result = instance_handler.power_on(client, instance_uuid, non_gpu=non_gpu)
            if wait_options is None:
                wait_result = None
            else:
                if not as_json:
                    mode = " in CPU-only mode" if non_gpu else ""
                    output.success(f"Power-on requested for instance {result['instance_uuid']}{mode}.")
                poll_interval, poll_timeout, poll_retry = wait_options
                wait_result = instance_handler.wait_for_instance(
                    client,
                    str(result["instance_uuid"]),
                    interval=poll_interval,
                    timeout=poll_timeout,
                    retry=poll_retry,
                    on_event=None if as_json else _render_wait_event,
                )
    except (ValueError, TimeoutError, AutoDLError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        if wait_result is None:
            output.render_json(result)
        else:
            output.render_json(
                {
                    **result,
                    "status": wait_result["status"],
                    "waited_seconds": wait_result["waited_seconds"],
                    "instance": wait_result["instance"],
                }
            )
        return

    if wait_result is None:
        mode = " in CPU-only mode" if non_gpu else ""
        output.success(f"Power-on requested for instance {result['instance_uuid']}{mode}.")
        return

    output.success(
        f"Instance {wait_result['instance_uuid']} reached status {wait_result['status']!r} "
        f"after {wait_result['waited_seconds']:g}s."
    )


@instance.command("power-off", help="Power an instance off.")
@click.argument("instance_uuid")
@click.pass_context
def power_off_command(ctx: click.Context, instance_uuid: str) -> None:
    """Power an instance off.

    The data disk is kept; AutoDL releases a powered-off instance after the
    retention window shown by ``instance list`` unless it is powered on again.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :raises click.ClickException: When the argument is blank, no token is
        configured, or the API call fails.
    """
    config = load_config()
    token = require_token(config)

    try:
        with build_client(token, config) as client:
            result = instance_handler.power_off(client, instance_uuid)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Power-off requested for instance {result['instance_uuid']}.")


#: ``shutdown`` is an alias for ``power-off``. Click registers the same command
#: object under a second name without touching the original one.
instance.add_command(power_off_command, "shutdown")


@instance.command("schedule-shutdown", help="Schedule an automatic shutdown at a given time.")
@click.argument("instance_uuid")
@click.option(
    "--at",
    "at_time",
    default=None,
    help="Shut down at this time; naive values are Beijing time (UTC+8).",
)
@click.option(
    "--in",
    "in_duration",
    default=None,
    help="Shut down after this duration (e.g. 30m, 4h, 1d2h).",
)
@click.pass_context
def schedule_shutdown_command(
    ctx: click.Context,
    instance_uuid: str,
    at_time: str | None,
    in_duration: str | None,
) -> None:
    """Schedule an instance to shut down automatically at a given time.

    Pass exactly one of ``--at`` (``YYYY-MM-DD HH:MM``, optionally with a UTC
    offset) and ``--in`` (a duration such as ``30m`` or ``1d2h``). Naive times
    are Beijing time (UTC+8); an aware time is converted to UTC+8. A time in the
    past is rejected. Re-running the command with a new time changes the
    existing schedule. The command does not ask for confirmation.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param at_time: Absolute time to shut down at; ``None`` when ``--in`` is used.
    :param in_duration: Delay before shutting down; ``None`` when ``--at`` is
        used.
    :raises click.ClickException: When neither or both of ``--at`` and ``--in``
        are given, a value cannot be parsed, or the time is in the past. Also
        raised when the argument is blank, no token is configured, or the API
        call fails.
    """
    if (at_time is None) == (in_duration is None):
        raise click.ClickException("Pass exactly one of --at and --in.")

    try:
        if at_time is not None:
            shutdown_at = _parse_at(at_time)
            if shutdown_at < _now_beijing():
                raise ValueError("--at must be in the future")
        else:
            shutdown_at = _now_beijing() + _parse_duration(in_duration or "")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    config = load_config()
    token = require_token(config)

    try:
        with build_client(token, config) as client:
            result = instance_handler.schedule_shutdown(client, instance_uuid, shutdown_at=shutdown_at)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Scheduled shutdown for instance {result['instance_uuid']} at {result['shutdown_at']} (UTC+8).")


@instance.command("cancel-shutdown", help="Cancel an instance's scheduled automatic shutdown.")
@click.argument("instance_uuid")
@click.pass_context
def cancel_shutdown_command(ctx: click.Context, instance_uuid: str) -> None:
    """Cancel an instance's scheduled automatic shutdown.

    There is no schedule left afterwards. The command does not ask for
    confirmation.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :raises click.ClickException: When the argument is blank, no token is
        configured, or the API call fails.
    """
    config = load_config()
    token = require_token(config)

    try:
        with build_client(token, config) as client:
            result = instance_handler.cancel_scheduled_shutdown(client, instance_uuid)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Cancelled the scheduled shutdown for instance {result['instance_uuid']}.")


@instance.command("reset", help="Reset an instance, rebuilding its system disk.")
@click.argument("instance_uuid")
@click.option("--yes", "-y", is_flag=True, help="Reset without asking for confirmation.")
@click.pass_context
def reset_command(ctx: click.Context, instance_uuid: str, yes: bool) -> None:
    """Reset an instance, rebuilding its system disk.

    The system disk is restored from the instance's image, so changes made
    outside the data disk are lost; the data disk itself is kept. The command
    asks for confirmation unless ``--yes`` is passed; use ``--yes`` in scripts.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param yes: Whether to skip the confirmation prompt.
    :raises click.ClickException: When the argument is blank, no token is
        configured, or the API call fails.
    :raises click.Abort: When the user declines the confirmation prompt.
    """
    config = load_config()
    token = require_token(config)
    if not yes:
        click.confirm(
            f"Reset instance {instance_uuid}? This rebuilds its system disk.",
            abort=True,
        )

    try:
        with build_client(token, config) as client:
            result = instance_handler.reset_instance(client, instance_uuid)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Reset requested for instance {result['instance_uuid']}.")


@instance.command("change-image", help="Change an instance's image, rebuilding its system disk.")
@click.argument("instance_uuid")
@click.argument("base_image_uuid")
@click.option("--yes", "-y", is_flag=True, help="Change the image without asking for confirmation.")
@click.pass_context
def change_image_command(
    ctx: click.Context,
    instance_uuid: str,
    base_image_uuid: str,
    yes: bool,
) -> None:
    """Change an instance's image, rebuilding its system disk.

    The system disk is rebuilt from the new base image, so changes made outside
    the data disk are lost; the data disk itself is kept. The command asks for
    confirmation unless ``--yes`` is passed; use ``--yes`` in scripts.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param base_image_uuid: Base-image UUID as printed by ``image list``.
    :param yes: Whether to skip the confirmation prompt.
    :raises click.ClickException: When an argument is blank, no token is
        configured, or the API call fails.
    :raises click.Abort: When the user declines the confirmation prompt.
    """
    config = load_config()
    token = require_token(config)
    if not yes:
        click.confirm(
            f"Change the image of instance {instance_uuid} to {base_image_uuid}? This rebuilds its system disk.",
            abort=True,
        )

    try:
        with build_client(token, config) as client:
            result = instance_handler.change_image(client, instance_uuid, base_image_uuid)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Image change requested for {result['instance_uuid']}: {result['base_image_uuid']}.")


@instance.command("release", help="Release an instance, deleting it and its data disk.")
@click.argument("instance_uuid")
@click.option("--yes", "-y", is_flag=True, help="Release without asking for confirmation.")
@click.pass_context
def release_command(ctx: click.Context, instance_uuid: str, yes: bool) -> None:
    """Release an instance, deleting it and its data disk.

    Release is irreversible: the instance and its data disk are deleted. The
    command asks for confirmation unless ``--yes`` is passed; use ``--yes`` in
    scripts.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param yes: Whether to skip the confirmation prompt.
    :raises click.ClickException: When the argument is blank, no token is
        configured, or the API call fails.
    :raises click.Abort: When the user declines the confirmation prompt.
    """
    config = load_config()
    token = require_token(config)
    if not yes:
        click.confirm(
            f"Release instance {instance_uuid}? This deletes it and its data disk.",
            abort=True,
        )

    try:
        with build_client(token, config) as client:
            result = instance_handler.release_instance(client, instance_uuid)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    except AutoDLError as exc:
        raise click.ClickException(str(exc)) from exc

    if ctx.obj and ctx.obj.get("json"):
        output.render_json(result)
        return

    output.success(f"Release requested for instance {result['instance_uuid']}.")


@instance.command("save-image", help="Save an instance as a custom image.")
@click.argument("instance_uuid")
@click.argument("image_name")
@click.option("--try-again", is_flag=True, help="Retry a previously failed save.")
@click.option("--wait", "wait_for", is_flag=True, help="Wait until the image save finishes.")
@click.option(
    "--interval",
    type=click.FloatRange(min=1),
    default=None,
    show_default=False,
    help="Seconds between status checks when --wait is set (default 10).",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0),
    default=None,
    show_default=False,
    help="Give up after this many seconds when --wait is set (default 0); 0 waits until interrupted.",
)
@click.option(
    "--retry",
    type=click.IntRange(min=0),
    default=None,
    show_default=False,
    help="Retry transient API errors during waiting up to this many times (default 0).",
)
@click.pass_context
def save_image_command(
    ctx: click.Context,
    instance_uuid: str,
    image_name: str,
    try_again: bool,
    wait_for: bool,
    interval: float | None,
    timeout: float | None,
    retry: int | None,
) -> None:
    """Save an instance as a custom image.

    AutoDL accepts the request and reports success immediately; the image may
    take longer to appear under the account's private images. ``--wait`` blocks
    until that save reports finished. The images matching the instance and
    image name are snapshotted before the request, so ``--try-again`` ignores
    the older finished or failed entry.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Instance UUID as printed by ``instance list``.
    :param image_name: Name for the new image.
    :param try_again: Whether AutoDL should retry a previously failed save.
    :param wait_for: Whether to wait until the image save finishes.
    :param interval: Seconds between status checks when waiting.
    :param timeout: Maximum seconds to wait; ``0`` waits until interrupted.
    :param retry: Consecutive transient polling errors to retry.
    :raises click.UsageError: When a tuning option is used without ``--wait``.
    :raises click.ClickException: When an argument is blank, no token is
        configured, or the API call fails.
    """
    wait_options = _resolve_wait_options(wait_for, interval, timeout, retry)
    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))

    try:
        with build_client(token, config) as client:
            previous_statuses: dict[int, str] | None = None
            if wait_options is not None:
                previous_statuses = image_handler.private_image_status_snapshot(
                    client,
                    instance_uuid,
                    image_name,
                )
            result = instance_handler.save_image(
                client,
                instance_uuid,
                image_name,
                try_again=try_again,
            )
            if wait_options is None:
                wait_result = None
            else:
                if not as_json:
                    output.success(
                        f"Save requested for instance {result['instance_uuid']} as image {result['image_name']!r}."
                    )
                poll_interval, poll_timeout, poll_retry = wait_options
                wait_result = image_handler.wait_for_private_image(
                    client,
                    instance_uuid=str(result["instance_uuid"]),
                    image_name=str(result["image_name"]),
                    previous_statuses=previous_statuses or {},
                    interval=poll_interval,
                    timeout=poll_timeout,
                    retry=poll_retry,
                    on_event=None if as_json else _render_wait_event,
                )
    except (ValueError, TimeoutError, AutoDLError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        if wait_result is None:
            output.render_json(result)
        else:
            output.render_json(
                {
                    **result,
                    "status": wait_result["status"],
                    "waited_seconds": wait_result["waited_seconds"],
                    "image": wait_result["image"],
                }
            )
        return

    if wait_result is None:
        output.success(f"Save requested for instance {result['instance_uuid']} as image {result['image_name']!r}.")
        return

    output.success(
        f"Image {wait_result['name']!r} finished saving after {wait_result['waited_seconds']:g}s "
        f"(ID {wait_result['image_id']})."
    )


@instance.command("create", help="Order a pay-as-you-go instance.")
@click.option(
    "--machine-id",
    "-m",
    default="",
    help="Order on this machine ID (from `autodl gpu machines`).",
)
@click.option(
    "--region",
    "-r",
    default="",
    help="Resolve a machine in this region (needs --gpu).",
)
@click.option(
    "--gpu",
    "-g",
    default="",
    help="GPU model to require when resolving a machine (needs --region).",
)
@click.option(
    "--image",
    "-i",
    "base_image_uuid",
    default="",
    help="Base-image UUID from `autodl image list`.",
)
@click.option(
    "--private-image",
    "private_image_uuid",
    default="",
    help="Private-image UUID from `autodl image list-private`.",
)
@click.option("--gpu-num", type=click.IntRange(min=1), default=1, show_default=True, help="Number of GPUs to request.")
@click.option("--name", "-n", default="", help="Instance name.")
@click.option(
    "--data-disk",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="Extra data-disk size in GB.",
)
@click.option("--wait", "wait_for", is_flag=True, help="Wait until the instance is running.")
@click.option(
    "--interval",
    type=click.FloatRange(min=1),
    default=None,
    show_default=False,
    help="Seconds between status checks when --wait is set (default 10).",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0),
    default=None,
    show_default=False,
    help="Give up after this many seconds when --wait is set (default 0); 0 waits until interrupted.",
)
@click.option(
    "--retry",
    type=click.IntRange(min=0),
    default=None,
    show_default=False,
    help="Retry transient API errors during waiting up to this many times (default 0).",
)
@click.pass_context
def create_command(
    ctx: click.Context,
    machine_id: str,
    region: str,
    gpu: str,
    base_image_uuid: str,
    private_image_uuid: str,
    gpu_num: int,
    name: str,
    data_disk: int,
    wait_for: bool,
    interval: float | None,
    timeout: float | None,
    retry: int | None,
) -> None:
    """Order a pay-as-you-go instance.

    Pass either ``--machine-id`` or both ``--region`` and ``--gpu``. In the
    latter case the first machine in that region with enough idle GPUs of the
    requested model is ordered on. Exactly one of ``--image`` and
    ``--private-image`` must be set. The command does not ask for
    confirmation: AutoDL returns the new instance UUID immediately, and the
    instance may take a moment to appear in ``instance list``. ``--wait``
    blocks until the new instance reports running.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param machine_id: Machine to order on; blank means resolve one.
    :param region: Region identifier used to resolve a machine.
    :param gpu: GPU model used to resolve a machine.
    :param base_image_uuid: Base-image UUID to boot from.
    :param private_image_uuid: Private-image UUID to boot from.
    :param gpu_num: Number of GPUs to request.
    :param name: Optional instance name.
    :param data_disk: Extra data-disk size in GB.
    :param wait_for: Whether to wait until the instance is running.
    :param interval: Seconds between status checks when waiting.
    :param timeout: Maximum seconds to wait; ``0`` waits until interrupted.
    :param retry: Consecutive transient polling errors to retry.
    :raises click.UsageError: When a tuning option is used without ``--wait``.
    :raises click.ClickException: When the selection options are inconsistent,
        an argument is invalid, no token is configured, or the API call fails.
    """
    wait_options = _resolve_wait_options(wait_for, interval, timeout, retry)
    if machine_id.strip() and (region.strip() or gpu.strip()):
        raise click.ClickException("Use either --machine-id or --region/--gpu, not both.")
    if not machine_id.strip() and not (region.strip() and gpu.strip()):
        raise click.ClickException("Pass --machine-id, or both --region and --gpu.")

    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))

    try:
        with build_client(token, config) as client:
            resolved_machine_id = machine_id.strip()
            if not resolved_machine_id:
                machine = instance_handler.select_machine(client, region=region, gpu=gpu, gpu_amount=gpu_num)
                resolved_machine_id = str(machine["machine_id"])
            result = instance_handler.create_instance(
                client,
                machine_id=resolved_machine_id,
                base_image_uuid=base_image_uuid,
                private_image_uuid=private_image_uuid,
                gpu_amount=gpu_num,
                instance_name=name,
                expand_data_disk=data_disk,
            )
            if wait_options is None:
                wait_result = None
            else:
                if not as_json:
                    output.success(f"Instance {result['instance_uuid']} ordered on machine {result['machine_id']}.")
                    output.info("Check its status with `autodl instance list`.")
                poll_interval, poll_timeout, poll_retry = wait_options
                wait_result = instance_handler.wait_for_instance(
                    client,
                    str(result["instance_uuid"]),
                    interval=poll_interval,
                    timeout=poll_timeout,
                    retry=poll_retry,
                    on_event=None if as_json else _render_wait_event,
                )
    except (ValueError, TimeoutError, AutoDLError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        if wait_result is None:
            output.render_json(result)
        else:
            output.render_json(
                {
                    **result,
                    "status": wait_result["status"],
                    "waited_seconds": wait_result["waited_seconds"],
                    "instance": wait_result["instance"],
                }
            )
        return

    if wait_result is None:
        output.success(f"Instance {result['instance_uuid']} ordered on machine {result['machine_id']}.")
        output.info("Check its status with `autodl instance list`.")
        return

    output.success(
        f"Instance {wait_result['instance_uuid']} reached status {wait_result['status']!r} "
        f"after {wait_result['waited_seconds']:g}s."
    )


@instance.command("clone", help="Clone an instance onto a machine.")
@click.argument("instance_uuid")
@click.option(
    "--machine-id",
    "-m",
    default="",
    help="Clone onto this machine ID (from `autodl gpu machines`).",
)
@click.option(
    "--region",
    "-r",
    default="",
    help="Resolve a machine in this region (needs --gpu).",
)
@click.option(
    "--gpu",
    "-g",
    default="",
    help="GPU model to require when resolving a machine (needs --region).",
)
@click.option(
    "--gpu-num",
    type=click.IntRange(min=1),
    default=None,
    help="Number of GPUs to request; defaults to the source instance's amount.",
)
@click.option("--name", "-n", default="", help="Name for the clone.")
@click.option(
    "--data-disk",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="Extra data-disk size in GB.",
)
@click.option(
    "--copy-data-disk/--no-copy-data-disk",
    default=True,
    help="Copy the source instance's data disk.",
)
@click.option(
    "--keep-service-address",
    is_flag=True,
    help="Keep the source instance's user service address.",
)
@click.option("--wait", "wait_for", is_flag=True, help="Wait until the clone is running.")
@click.option(
    "--interval",
    type=click.FloatRange(min=1),
    default=None,
    show_default=False,
    help="Seconds between status checks when --wait is set (default 10).",
)
@click.option(
    "--timeout",
    type=click.FloatRange(min=0),
    default=None,
    show_default=False,
    help="Give up after this many seconds when --wait is set (default 0); 0 waits until interrupted.",
)
@click.option(
    "--retry",
    type=click.IntRange(min=0),
    default=None,
    show_default=False,
    help="Retry transient API errors during waiting up to this many times (default 0).",
)
@click.pass_context
def clone_command(
    ctx: click.Context,
    instance_uuid: str,
    machine_id: str,
    region: str,
    gpu: str,
    gpu_num: int | None,
    name: str,
    data_disk: int,
    copy_data_disk: bool,
    keep_service_address: bool,
    wait_for: bool,
    interval: float | None,
    timeout: float | None,
    retry: int | None,
) -> None:
    """Clone an instance onto a machine.

    Pass either ``--machine-id`` or both ``--region`` and ``--gpu``. In the
    latter case the first machine in that region with enough idle GPUs of the
    requested model is used. The image is inherited from the source instance.
    ``--gpu-num`` defaults to the source instance's GPU count. The command does
    not ask for confirmation: AutoDL returns the new instance UUID immediately,
    and the clone may take a moment to appear in ``instance list``. ``--wait``
    blocks until the clone reports running.

    :param ctx: Click context; ``ctx.obj["json"]`` selects JSON output.
    :param instance_uuid: Source instance UUID as printed by ``instance list``.
    :param machine_id: Machine to clone onto; blank means resolve one.
    :param region: Region identifier used to resolve a machine.
    :param gpu: GPU model used to resolve a machine.
    :param gpu_num: Number of GPUs to request; ``None`` inherits the source's.
    :param name: Optional name for the clone.
    :param data_disk: Extra data-disk size in GB.
    :param copy_data_disk: Whether to copy the source instance's data disk.
    :param keep_service_address: Whether to keep the source's user service
        address.
    :param wait_for: Whether to wait until the clone is running.
    :param interval: Seconds between status checks when waiting.
    :param timeout: Maximum seconds to wait; ``0`` waits until interrupted.
    :param retry: Consecutive transient polling errors to retry.
    :raises click.UsageError: When a tuning option is used without ``--wait``.
    :raises click.ClickException: When the selection options are inconsistent,
        an argument is invalid, no token is configured, or the API call fails.
    """
    wait_options = _resolve_wait_options(wait_for, interval, timeout, retry)
    if machine_id.strip() and (region.strip() or gpu.strip()):
        raise click.ClickException("Use either --machine-id or --region/--gpu, not both.")
    if not machine_id.strip() and not (region.strip() and gpu.strip()):
        raise click.ClickException("Pass --machine-id, or both --region and --gpu.")

    config = load_config()
    token = require_token(config)
    as_json = bool(ctx.obj and ctx.obj.get("json"))

    try:
        with build_client(token, config) as client:
            source = instance_handler.resolve_clone_source(client, instance_uuid)
            gpu_amount = source["gpu_amount"] if gpu_num is None else gpu_num
            resolved_machine_id = machine_id.strip()
            if not resolved_machine_id:
                machine = instance_handler.select_machine(client, region=region, gpu=gpu, gpu_amount=gpu_amount)
                resolved_machine_id = str(machine["machine_id"])
            result = instance_handler.clone_instance(
                client,
                str(source["instance_uuid"]),
                machine_id=resolved_machine_id,
                base_image_uuid=str(source["base_image_uuid"]),
                private_image_uuid=str(source["private_image_uuid"]),
                gpu_amount=gpu_amount,
                instance_name=name,
                expand_data_disk=data_disk,
                copy_data_disk=copy_data_disk,
                keep_src_user_service_address=keep_service_address,
            )
            if wait_options is None:
                wait_result = None
            else:
                if not as_json:
                    output.success(
                        f"Instance {result['instance_uuid']} cloned from {result['source_instance_uuid']} "
                        f"on machine {result['machine_id']}."
                    )
                    output.info("Check its status with `autodl instance list`.")
                poll_interval, poll_timeout, poll_retry = wait_options
                wait_result = instance_handler.wait_for_instance(
                    client,
                    str(result["instance_uuid"]),
                    interval=poll_interval,
                    timeout=poll_timeout,
                    retry=poll_retry,
                    on_event=None if as_json else _render_wait_event,
                )
    except (ValueError, TimeoutError, AutoDLError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        if wait_result is None:
            output.render_json(result)
        else:
            output.render_json(
                {
                    **result,
                    "status": wait_result["status"],
                    "waited_seconds": wait_result["waited_seconds"],
                    "instance": wait_result["instance"],
                }
            )
        return

    if wait_result is None:
        output.success(
            f"Instance {result['instance_uuid']} cloned from {result['source_instance_uuid']} "
            f"on machine {result['machine_id']}."
        )
        output.info("Check its status with `autodl instance list`.")
        return

    output.success(
        f"Instance {wait_result['instance_uuid']} reached status {wait_result['status']!r} "
        f"after {wait_result['waited_seconds']:g}s."
    )


def register_instance(main_group: click.Group) -> click.Group:
    """Register the ``instance`` command group on ``main_group``.

    :param main_group: Root Click group.
    :returns: The same group, for chaining.
    """
    main_group.add_command(instance)
    return main_group
