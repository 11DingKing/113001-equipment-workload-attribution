"""库管核对入口：按料仓查看额度版本、剩余量，以及某次领用的受阻原因。

用法::

    python3 check_quota.py --plan batch-m --bin A
    python3 check_quota.py --plan batch-m --bin A --at 45 --blockage permit-1
"""

import argparse
import json
from pathlib import Path

from requisition import AuthorizationService, Denied, load_dataset


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='核对合成资料的领料额度')
    parser.add_argument('--directory', type=Path,
                        default=Path(__file__).parent / 'records')
    parser.add_argument('--plan', required=True)
    parser.add_argument('--bin', required=True)
    parser.add_argument('--revision', type=int,
                        help='指定额度版本；缺省取当前修订')
    parser.add_argument('--at', type=float,
                        help='以该业务时刻判断当前修订和受阻原因')
    parser.add_argument('--permit', dest='permit_id',
                        help='追查某个许可在 --at 时刻是否受 block')
    return parser


def main() -> None:
    parser = build_parser()
    options = parser.parse_args()
    try:
        service = AuthorizationService(load_dataset(options.directory))
        report = service.reconcile(options.plan, options.bin,
                                   revision=options.revision, now=options.at)
        if options.permit_id:
            if options.at is None:
                parser.error('--permit 需要配合 --at')
            report['blockage'] = service.blockage(options.permit_id, options.at)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, ValueError, Denied) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
