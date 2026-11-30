"""查看本地来源的登记编号，供合成数据对账。"""
import argparse
import json
from pathlib import Path


def read_source(path):
    records = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(records, list):
        raise ValueError(f'{path.name} 应为记录数组')
    seen = set()
    for record in records:
        name = record.get('id') if isinstance(record, dict) else None
        if not isinstance(name, str) or not name or name in seen:
            raise ValueError(f'{path.name} 含无效或重复编号')
        seen.add(name)
    return records


def _summarize(record):
    """每类记录给一行可读摘要，便于人工对账。"""
    if 'station' in record and 'plan' in record:
        return (f"回执 {record['plan']} r{record['revision']} "
                f"{record['bin']}×{record['units']} @ {record.get('station')} "
                f"<- {record.get('workload')}")
    if 'station' in record:
        status = '在用' if record.get('active', True) else '停用'
        replaced = f" (替代 {record['replaces']})" if record.get('replaces') else ''
        return (f"设备 {record['site']}/{record['station']} "
                f"{record.get('bins')} {status}{replaced}")
    if 'plan' in record:
        return (f"计划 {record['plan']} 修订 {record['revision']} "
                f"{record.get('bins')} 由 {record.get('by')} @ {record.get('at')}")
    until = record.get('until')
    window = '未登记结束' if until is None else f"至 {until}"
    return (f"值班 {record.get('person')} @ {record.get('site')} "
            f"从 {record.get('from_minute')} {window}")


def inventory(directory, source=None):
    files = sorted(directory.glob('*.json'))
    if source is not None:
        files = [path for path in files if path.stem == source]
        if not files:
            raise ValueError(f'没有来源 {source}')
    return {path.stem: [item['id'] for item in read_source(path)] for path in files}


def digest(path):
    """逐条摘要，用于人工核对资料是否自洽。"""
    return [{'id': record['id'], 'summary': _summarize(record)}
            for record in read_source(path)]


def main():
    parser = argparse.ArgumentParser(description='核对合成登记记录的编号')
    parser.add_argument('--directory', type=Path, default=Path(__file__).parent / 'records')
    parser.add_argument('--source', help='只查看指定来源')
    parser.add_argument('--detail', action='store_true', help='逐条显示摘要')
    options = parser.parse_args()
    try:
        if options.detail:
            files = sorted(options.directory.glob('*.json'))
            if options.source is not None:
                files = [path for path in files if path.stem == options.source]
                if not files:
                    raise ValueError(f'没有来源 {options.source}')
            result = {path.stem: digest(path) for path in files}
        else:
            result = inventory(options.directory, options.source)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
