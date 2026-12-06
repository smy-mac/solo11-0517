"""Offline command line entry point."""
import argparse
import json
import sqlite3
from pathlib import Path
from . import query
from .service import COMMANDS, execute
from .store import Rejection, Store, dump, integer, require


def json_object(pairs):
    value = {}
    for key, item in pairs:
        require(key not in value)
        value[key] = item
    return value


class Parser(argparse.ArgumentParser):
    def error(self, message):
        print(dump(dict(result='rejected', event_id=None, object=None, version=None,
                        reasons=['INVALID_INPUT'], detail=message)))
        raise SystemExit(2)


def parser():
    from .demo import SCENARIOS
    root = Parser(description='离线沥青路面施工实绩簿')
    sub = root.add_subparsers(dest='system', required=True)
    init = sub.add_parser('init')
    init.add_argument('--db', required=True)
    demo = sub.add_parser('demo')
    demo.add_argument('--scenario', choices=SCENARIOS, required=True)
    show = sub.add_parser('show')
    show.add_argument('--db', required=True)
    show.add_argument('kind', choices=('event', 'batch', 'aggregate', 'binder', 'sealant', 'strip', 'cell', 'joint', 'section'))
    show.add_argument('object')
    show.add_argument('sub', nargs='?')
    show.add_argument('--generation', type=int)
    show.add_argument('--minute', type=int)
    show.add_argument('--credential', help='接缝刷新凭据；提供时走轻量增量刷新（仅 joint）')
    refresh = sub.add_parser('refresh', help='轻量刷新接缝准备清单（凭据增量）')
    refresh.add_argument('--db', required=True)
    refresh.add_argument('--joint', help='缝名；持有 --credential 时可省略，以凭据所记缝为准')
    refresh.add_argument('--minute', type=int, help='评价分钟；缺省取账簿最新报送分钟')
    refresh.add_argument('--credential', help='首次刷新返回的凭据；省略则返回全缝清单并签发凭据')
    for system, commands in COMMANDS.items():
        operations = sub.add_parser(system).add_subparsers(dest='action', required=True)
        for action in commands:
            command = operations.add_parser(action)
            command.add_argument('--db', required=True)
            options = command.add_mutually_exclusive_group(required=True)
            options.add_argument('--event', metavar='FILE', help='本地 JSON 文件')
            options.add_argument('--json', help='内联 JSON 载荷')
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    output = dict(result='accepted', event_id=None, object=getattr(args, 'object', None), version=None, reasons=[])
    code = 0
    try:
        if args.system == 'demo':
            from .demo import run
            output.update(detail=run(args.scenario))
        else:
            with Store(args.db) as store:
                if args.system == 'init':
                    store.initialize()
                    output.update(version=1)
                elif args.system == 'show':
                    require((args.sub is not None) == (args.kind in ('cell', 'section')))
                    require(args.generation is None or args.sub is not None)
                    if args.generation is not None:
                        integer(args.generation, 1)
                    if args.minute is not None:
                        integer(args.minute, 0)
                    if getattr(args, 'credential', None) is not None:
                        require(args.kind == 'joint', 'INVALID_INPUT')
                        output['detail'] = query.refresh(
                            store, args.object, args.minute, args.credential)
                    else:
                        output['detail'] = query.show(
                            store, args.kind, args.object, args.sub,
                            args.generation, args.minute)
                elif args.system == 'refresh':
                    require(args.joint is not None or args.credential is not None, 'MISSING_SOURCE')
                    if args.minute is not None:
                        integer(args.minute, 0)
                    output['detail'] = query.refresh(
                        store, args.joint, args.minute, args.credential)
                else:
                    text = Path(args.event).read_text(encoding='utf-8') if args.event else args.json
                    event = json.loads(text, object_pairs_hook=json_object)
                    if isinstance(event, dict):
                        output.update(event_id=event.get('event_id'), object=event.get('object'))
                    output = execute(store, args.system, args.action, event)
                    code = 2 if output['result'] == 'rejected' else 0
    except (Rejection, ValueError, OSError) as error:
        output.update(result='rejected', reasons=list(error.codes) if isinstance(error, Rejection) else ['INVALID_INPUT'])
        code = 2
    except sqlite3.Error:
        output.update(result='storage_failure', reasons=['STORAGE_FAILURE'])
        code = 3
    print(dump(output))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
