#!/usr/bin/env python3
"""InnoGames Monitoring Plugins - PostgreSQL grouped health check

One script for groups of related PostgreSQL checks.  A group collects
everything it needs in a single query, so its rules can look at several
signals together and name the cause of a problem together with a tip on
how to fix it.

Current groups:

    replication     Replication slots, WAL directory size and WAL archiving

Adding a group means adding an entry to GROUPS: the SQL collectors it needs,
the rules evaluating the collected data and its command line arguments.

The script connects with psql through the local socket as the calling
system user and requires PostgreSQL 12 or newer.

Copyright (c) 2026 InnoGames GmbH
"""
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.  IN NO EVENT SHALL
# THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

import json
import os
import re
import subprocess
import sys
from argparse import ArgumentParser, ArgumentTypeError, Namespace
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

OK = 0
WARNING = 1
CRITICAL = 2
UNKNOWN = 3

STATE_NAMES = {
    OK: 'OK',
    WARNING: 'WARNING',
    CRITICAL: 'CRITICAL',
    UNKNOWN: 'UNKNOWN',
}
# UNKNOWN must not hide a real problem, but it is worse than OK
STATE_SEVERITY = {OK: 0, UNKNOWN: 1, WARNING: 2, CRITICAL: 3}

DURATION_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}

QUERY_TIMEOUT_SECONDS = 20


@dataclass
class Finding:
    """One line of the check result, with optional tips for the operator"""

    state: int
    message: str
    tips: List[str] = field(default_factory=list)


Data = Dict[str, Any]
Rule = Callable[[Data, Namespace], Iterator[Finding]]


@dataclass
class Group:
    """A set of rules evaluated on the data of one query

    Every collector is a SQL query returning a single json value.  The
    results are passed to the rules as a dict keyed by the collector name.
    """

    description: str
    collectors: Dict[str, str]
    rules: List[Rule]
    add_arguments: Callable[[ArgumentParser], None]


def main() -> None:
    args = parse_args()
    group = GROUPS[args.group]

    try:
        data = collect(group.collectors, args.dbname)
    except CollectError as error:
        print(f'UNKNOWN - {error}')
        sys.exit(UNKNOWN)

    findings = []
    for rule in group.rules:
        findings.extend(rule(data, args))

    state, output = render(findings)
    print(output)
    sys.exit(state)


def parse_args() -> Namespace:
    parser = ArgumentParser(description=__doc__.splitlines()[0])
    subparsers = parser.add_subparsers(dest='group', metavar='GROUP')
    subparsers.required = True

    for name, group in GROUPS.items():
        subparser = subparsers.add_parser(name, help=group.description)
        subparser.add_argument(
            '--dbname',
            default='postgres',
            help='Database to connect to (default: %(default)s)',
        )
        group.add_arguments(subparser)

    return parser.parse_args()


#
# Collecting
#


class CollectError(Exception):
    pass


def collect(collectors: Dict[str, str], dbname: str) -> Data:
    """Run all collectors in one query and return their results by name"""
    query = 'SELECT jsonb_build_object({})'.format(
        ', '.join(f"'{name}', ({sql})" for name, sql in collectors.items())
    )
    env = dict(
        os.environ,
        PGOPTIONS=f'-c statement_timeout={QUERY_TIMEOUT_SECONDS}s',
    )

    try:
        output = subprocess.check_output(
            # Without a terminal a password prompt can only fail, -w turns
            # it into a clear authentication error
            ['psql', '-XqtAw', '-v', 'ON_ERROR_STOP=1', '-c', query, dbname],
            # Keep stderr separate, so warnings like collation version
            # mismatches after libc upgrades don't pollute the result
            stderr=subprocess.PIPE,
            env=env,
            timeout=QUERY_TIMEOUT_SECONDS + 5,
        )
    except subprocess.CalledProcessError as error:
        raise CollectError(
            f'Query failed: {error.stderr.decode().strip()}'
        ) from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CollectError(f'Could not run psql: {error}') from error

    try:
        return json.loads(output.decode())
    except ValueError as error:
        raise CollectError(f'Unexpected psql output: {error}') from error


# pg_current_wal_lsn() raises an error during recovery
CURRENT_LSN = (
    'CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()'
    ' ELSE pg_current_wal_lsn() END'
)

SERVER_COLLECTOR = """
    SELECT jsonb_build_object(
        'now', extract(epoch FROM now()),
        'in_recovery', pg_is_in_recovery(),
        'archive_mode', current_setting('archive_mode'),
        'max_wal_size_bytes', pg_size_bytes(current_setting('max_wal_size')),
        'wal_segment_bytes',
            pg_size_bytes(current_setting('wal_segment_size')),
        'wal_keep_bytes', pg_size_bytes(current_setting('wal_keep_size', true))
    )
"""

# Columns like wal_status (13+), inactive_since and synced (17+) don't exist
# on every supported version.  Converting the whole row to json gives us
# whatever the running version has, and missing keys read as NULL.
SLOTS_COLLECTOR = f"""
    SELECT coalesce(jsonb_agg(to_jsonb(s) || jsonb_build_object(
        'retained_bytes', pg_wal_lsn_diff({CURRENT_LSN}, s.restart_lsn),
        'inactive_seconds', extract(epoch FROM
            now() - (to_jsonb(s) ->> 'inactive_since')::timestamptz
        )
    )), '[]')
    FROM pg_replication_slots s
"""

WAL_COLLECTOR = """
    SELECT jsonb_build_object(
        'count', count(*),
        'bytes', coalesce(sum(size), 0)
    )
    FROM pg_ls_waldir()
    WHERE name ~ '^[0-9A-F]{24}$'
"""

# A .ready file is written when its segment is finished and stays untouched
# until the segment is archived, so the age of the oldest one is how long
# archiving is behind.  This holds for a failing archive_command as well as
# for a hanging one, which never shows up in pg_stat_archiver.
ARCHIVER_COLLECTOR = """
    SELECT to_jsonb(a) || jsonb_build_object(
        'ready_count', r.ready_count,
        'oldest_ready_seconds', r.oldest_ready_seconds,
        'last_attempt_failed', a.last_failed_time IS NOT NULL AND (
            a.last_archived_time IS NULL
            OR a.last_failed_time > a.last_archived_time
        )
    )
    FROM pg_stat_archiver a, (
        SELECT
            count(*) AS ready_count,
            extract(epoch FROM now() - min(modification))
                AS oldest_ready_seconds
        FROM pg_ls_archive_statusdir()
        WHERE name LIKE '%.ready'
    ) r
"""

STANDBYS_COLLECTOR = """
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'pid', r.pid,
        'application_name', r.application_name,
        'state', r.state
    )), '[]')
    FROM pg_stat_replication r
"""


#
# Rules of the replication group
#


def describe_role(data: Data, args: Namespace) -> Iterator[Finding]:
    """Tell which role the instance has and who is attached to it"""
    role = 'standby' if data['server']['in_recovery'] else 'primary'
    receivers = [
        '{} ({})'.format(s['application_name'] or s['pid'], s['state'])
        for s in data['standbys']
    ]
    if receivers:
        yield Finding(OK, f'{role} with WAL receivers: {", ".join(receivers)}')
    else:
        yield Finding(OK, f'{role} without WAL receivers')


def check_slots(data: Data, args: Namespace) -> Iterator[Finding]:
    """Check replication slots for inactivity and for the WAL they pin"""
    tracker = InactivityTracker(args.state_file, data['server']['now'])
    healthy = 0

    for slot in data['slots']:
        # Temporary slots are dropped together with their session
        if slot.get('temporary'):
            continue

        state, facts, tips = evaluate_slot(
            slot,
            tracker,
            data['server']['max_wal_size_bytes'],
            args,
        )
        if state == OK:
            healthy += 1
            continue
        yield Finding(
            state,
            'slot {} ({}): {}'.format(
                slot['slot_name'],
                slot['slot_type'],
                ', '.join(facts),
            ),
            tips,
        )

    try:
        tracker.save()
    except OSError as error:
        yield Finding(
            UNKNOWN,
            f'cannot save slot state to {args.state_file}: {error}',
            ['Slot inactivity time is not tracked until this is writable.'],
        )

    yield Finding(OK, f'{healthy} replication slots healthy')


def evaluate_slot(
    slot: Data,
    tracker: 'InactivityTracker',
    max_wal_size: int,
    args: Namespace,
) -> Tuple[int, List[str], List[str]]:
    """Return the state of a slot, facts describing it and tips to fix it"""
    name = slot['slot_name']
    state = OK
    facts = []
    tips = []

    # The primary keeps synced slots of a standby up to date itself, nothing
    # is supposed to connect to them before a failover.
    if not slot['active'] and not slot.get('synced'):
        seconds = slot['inactive_seconds']
        if seconds is None:
            seconds = tracker.inactive_seconds(name)
        facts.append(f'inactive for {format_duration(seconds)}')
        # An abandoned slot pins WAL until the disk is full.  On a quiet
        # instance this takes days, so inactivity alone is reported long
        # before the size thresholds.  A healthy consumer keeps the slot
        # active even without any traffic (walsender keepalives), so a
        # cluster with no activity stays OK.
        if (
            seconds >= args.slot_inactive
            and (slot['retained_bytes'] or 0)
            >= max_wal_size * args.slot_inactive_retained
        ):
            state = WARNING
            tips.append(
                'Nothing consumes this slot. Check if its consumer still '
                'exists ("repmgr cluster show" for physical slots, the '
                'subscriber for logical ones) and bring it back.'
            )
            tips.append(
                'If the consumer is gone for good or became a repmgr '
                f"witness, drop it: SELECT pg_drop_replication_slot('{name}');"
            )
    elif slot['active']:
        facts.append('active')

    retained = slot['retained_bytes']
    if retained is not None:
        facts.append(f'retains {format_bytes(retained)} of WAL')
        level = grade(
            retained,
            (
                max_wal_size * args.slot_retained[0],
                max_wal_size * args.slot_retained[1],
            ),
        )
        if level != OK:
            state = worst(state, level)
            if slot['active']:
                tips.append(
                    'The consumer is connected but far behind, see '
                    'pg_stat_replication for pid {}.'.format(
                        slot.get('active_pid'),
                    )
                )
            tips.append(
                'WAL behind restart_lsn of the slot is never removed, it '
                'keeps growing until the disk is full.'
            )

    wal_status = slot.get('wal_status')
    if wal_status in ('unreserved', 'lost'):
        state = CRITICAL
        facts.append(f'wal_status is {wal_status}')
        if wal_status == 'lost':
            tips.append(
                'Required WAL is already removed, so the slot is unusable. '
                'Drop it and rebuild its consumer (repmgr standby clone, '
                'or recreate the subscription).'
            )
        else:
            tips.append(
                'The slot is over max_slot_wal_keep_size and loses its WAL '
                'at the next checkpoint. The consumer must catch up now.'
            )

    return state, facts, tips


class InactivityTracker:
    """Remember since when slots are inactive

    PostgreSQL exposes this itself only since version 17 (inactive_since).
    For older versions we keep the time we first saw a slot inactive.
    """

    def __init__(self, path: str, now: float) -> None:
        self.path = path
        self.now = now
        self.previous = self._load()
        self.current: Dict[str, float] = {}

    def _load(self) -> Dict[str, float]:
        try:
            with open(self.path) as fd:
                state = json.load(fd)
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def inactive_seconds(self, slot_name: str) -> float:
        first_seen = self.previous.get(slot_name, self.now)
        self.current[slot_name] = first_seen
        return self.now - first_seen

    def save(self) -> None:
        if self.current == self.previous:
            return
        temp_path = f'{self.path}.{os.getpid()}'
        with open(temp_path, 'w') as fd:
            json.dump(self.current, fd)
        os.replace(temp_path, self.path)


def check_wal_size(data: Data, args: Namespace) -> Iterator[Finding]:
    """Check the size of the WAL directory against max_wal_size"""
    wal = data['wal']
    max_wal_size = data['server']['max_wal_size_bytes']
    thresholds = (
        max_wal_size * args.wal_factor[0],
        max_wal_size * args.wal_factor[1],
    )
    state = grade(wal['bytes'], thresholds)
    message = 'pg_wal has {} segments ({}), max_wal_size is {}'.format(
        wal['count'],
        format_bytes(wal['bytes']),
        format_bytes(max_wal_size),
    )

    yield Finding(
        state,
        message,
        explain_wal_retention(data) if state != OK else [],
    )


def explain_wal_retention(data: Data) -> List[str]:
    """Find out what keeps PostgreSQL from removing old WAL"""
    server = data['server']
    causes = []

    slots = sorted(
        (s for s in data['slots'] if s['retained_bytes'] is not None),
        key=lambda s: s['retained_bytes'],
        reverse=True,
    )
    if slots and slots[0]['retained_bytes'] > server['max_wal_size_bytes']:
        slot = slots[0]
        causes.append(
            'Replication slot {} ({}) pins {} of it.'.format(
                slot['slot_name'],
                'active' if slot['active'] else 'inactive',
                format_bytes(slot['retained_bytes']),
            )
        )

    if archiver_runs(server):
        archiver = data['archiver']
        ready_bytes = archiver['ready_count'] * server['wal_segment_bytes']
        if ready_bytes > server['max_wal_size_bytes']:
            causes.append(
                '{} segments ({}) are kept because they wait for '
                'archiving.'.format(
                    archiver['ready_count'],
                    format_bytes(ready_bytes),
                )
            )

    wal_keep = server['wal_keep_bytes']
    if wal_keep and wal_keep > server['max_wal_size_bytes']:
        causes.append(
            f'wal_keep_size is {format_bytes(wal_keep)}, more than '
            'max_wal_size.'
        )

    if not causes:
        causes.append(
            'No slot, archiver backlog or wal_keep_size explains it. Look '
            'for a write burst or a checkpoint that takes very long '
            '(log_checkpoints in the PostgreSQL log).'
        )
    return causes


def check_archiver(data: Data, args: Namespace) -> Iterator[Finding]:
    """Check if WAL archiving keeps up and succeeds"""
    server = data['server']
    if not archiver_runs(server):
        return

    archiver = data['archiver']
    ready_count = archiver['ready_count']
    ready_warning, ready_critical = args.archive_ready
    if ready_critical is None:
        # A backlog of a whole max_wal_size means archiving is far from
        # keeping up with the WAL generation
        ready_critical = max(
            server['max_wal_size_bytes'] // server['wal_segment_bytes'],
            ready_warning,
        )

    state = grade(ready_count, (ready_warning, ready_critical))
    facts = [f'{ready_count} segments wait for archiving']
    tips = []
    if state != OK:
        tips.append(
            'archive_command is slower than the WAL generation or fails. '
            'Segments stay in pg_wal until they are archived.'
        )

    failed = archiver['last_attempt_failed']
    if failed:
        facts.append(
            'last attempt failed on {}'.format(archiver['last_failed_wal'])
        )

    oldest_seconds = archiver['oldest_ready_seconds']
    if oldest_seconds is not None:
        facts.append(f'oldest waits for {format_duration(oldest_seconds)}')
        level = grade(oldest_seconds, args.archive_wait)
        if level != OK:
            state = worst(state, level)
            if failed:
                tips.append(
                    'Find the error of archive_command in the PostgreSQL '
                    'log, and check that the archive target is reachable '
                    'and not full.'
                )
            else:
                tips.append(
                    'pg_stat_archiver reports no failure, so archive_command '
                    'is slow or hangs. Look at the running archive_command '
                    'process of the archiver.'
                )

    yield Finding(state, 'archiver: ' + ', '.join(facts), tips)


def archiver_runs(server: Data) -> bool:
    """Tell if this instance archives its WAL in its current role"""
    if server['archive_mode'] == 'always':
        return True
    return server['archive_mode'] == 'on' and not server['in_recovery']


def add_replication_arguments(parser: ArgumentParser) -> None:
    parser.add_argument(
        '--slot-inactive',
        type=parse_duration,
        default=3600,
        metavar='DURATION',
        help=(
            'Time after which an inactive replication slot is a warning '
            '(default: 1h)'
        ),
    )
    parser.add_argument(
        '--slot-inactive-retained',
        type=float,
        default=0.0,
        metavar='FACTOR',
        help=(
            'WAL an inactive replication slot must also retain to be '
            'reported, as a multiple of max_wal_size (default: %(default)s)'
        ),
    )
    parser.add_argument(
        '--slot-retained',
        type=threshold_pair(float),
        default=(2.0, 4.0),
        metavar='WARNING,CRITICAL',
        help=(
            'WAL a replication slot may retain as a multiple of '
            'max_wal_size (default: 2,4)'
        ),
    )
    parser.add_argument(
        '--wal-factor',
        type=threshold_pair(float),
        default=(3.0, 4.0),
        metavar='WARNING,CRITICAL',
        help=(
            'Size the WAL directory may have as a multiple of max_wal_size '
            '(default: 3,4)'
        ),
    )
    parser.add_argument(
        '--archive-ready',
        type=threshold_pair(int, optional_critical=True),
        default=(50, None),
        metavar='WARNING[,CRITICAL]',
        help=(
            'Number of WAL segments which may wait for archiving '
            '(default: 50, critical at the segment count of max_wal_size)'
        ),
    )
    parser.add_argument(
        '--archive-wait',
        type=threshold_pair(parse_duration),
        default=(600, 3600),
        metavar='WARNING,CRITICAL',
        help=(
            'Time a finished WAL segment may wait for archiving '
            '(default: 10m,1h)'
        ),
    )
    parser.add_argument(
        '--state-file',
        default='/var/tmp/check_postgres_health_slots.json',
        help=(
            'File to remember since when slots are inactive, used before '
            'PostgreSQL 17 (default: %(default)s)'
        ),
    )


GROUPS = {
    'replication': Group(
        description='Replication slots, WAL directory size and WAL archiving',
        collectors={
            'server': SERVER_COLLECTOR,
            'slots': SLOTS_COLLECTOR,
            'wal': WAL_COLLECTOR,
            'archiver': ARCHIVER_COLLECTOR,
            'standbys': STANDBYS_COLLECTOR,
        },
        rules=[
            check_slots,
            check_wal_size,
            check_archiver,
            describe_role,
        ],
        add_arguments=add_replication_arguments,
    ),
}


#
# Helpers shared by all groups
#


def grade(value: float, thresholds: Tuple[float, float]) -> int:
    """Return the state for a value which is bad when it is high"""
    warning, critical = thresholds
    if value >= critical:
        return CRITICAL
    if value >= warning:
        return WARNING
    return OK


def worst(*states: int) -> int:
    return max(states, key=STATE_SEVERITY.__getitem__)


def render(findings: List[Finding]) -> Tuple[int, str]:
    """Build the plugin output, problems first and each with its tips"""
    state = worst(OK, *(f.state for f in findings))
    ordered = sorted(
        findings,
        key=lambda f: STATE_SEVERITY[f.state],
        reverse=True,
    )

    # The first line is all most notification channels show
    headline = [f.message for f in ordered if (f.state != OK) == (state != OK)]
    lines = ['{} - {}'.format(STATE_NAMES[state], '; '.join(headline))]

    if state != OK:
        for finding in ordered:
            lines.append(f'[{STATE_NAMES[finding.state]}] {finding.message}')
            lines.extend(f'    tip: {tip}' for tip in finding.tips)

    return state, '\n'.join(lines)


def threshold_pair(
    convert: Callable[[str], Any],
    optional_critical: bool = False,
) -> Callable[[str], Tuple[Any, Optional[Any]]]:
    """Return an argparse type for a "WARNING,CRITICAL" argument"""

    def parse(value: str) -> Tuple[Any, Optional[Any]]:
        parts = value.split(',')
        if len(parts) == 1 and optional_critical:
            parts.append('')
        if len(parts) != 2:
            raise ArgumentTypeError(f'"{value}" is not WARNING,CRITICAL')
        try:
            warning = convert(parts[0])
            critical = convert(parts[1]) if parts[1] else None
        except ValueError as error:
            raise ArgumentTypeError(str(error)) from error
        if critical is None and not optional_critical:
            raise ArgumentTypeError(f'"{value}" has no critical threshold')
        if critical is not None and critical < warning:
            raise ArgumentTypeError(f'critical is below warning in "{value}"')
        return warning, critical

    return parse


def parse_duration(value: str) -> int:
    match = re.fullmatch(r'(\d+)\s*([smhd])', value.strip())
    if not match:
        raise ValueError(f'"{value}" is not a duration like 30m, 6h or 2d')
    return int(match.group(1)) * DURATION_UNITS[match.group(2)]


def format_duration(seconds: float) -> str:
    for unit, length in (('d', 86400), ('h', 3600), ('m', 60)):
        if seconds >= length:
            return f'{seconds / length:.1f}{unit}'
    return f'{int(seconds)}s'


def format_bytes(size: float) -> str:
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if abs(size) < 1024:
            return f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} TiB'


if __name__ == '__main__':
    main()
