"""读入并校验合成资料，提供业务时钟上的有效区间判断。

时间均为同一业务时钟的相对分钟，资料本身不声明时钟。所有带 ``at`` 的记录
共享这个时钟，因此服务显式接收 ``now``，而不是读取系统时间。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class RecordError(ValueError):
    """资料缺字段、类型不对或编号重复。"""


def _data(moment: Any) -> float:
    """记录里的时刻必须是非负有限数。"""
    if isinstance(moment, bool) or not isinstance(moment, (int, float)):
        raise RecordError(f'时刻应为数字：{moment!r}')
    if not math.isfinite(moment) or moment < 0:
        raise RecordError(f'时刻应为非负有限数：{moment!r}')
    return float(moment)


def _units(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RecordError(f'数量应为数字：{value!r}')
    if not math.isfinite(value):
        raise RecordError(f'数量应有限：{value!r}')
    if value < 0:
        # 修订把数量归零表示撤销该料仓，因此允许 0，但不允许负数。
        raise RecordError(f'数量不应为负：{value!r}')
    return float(value)


def _name(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RecordError(f'{field} 应为非空字符串：{value!r}')
    return value


def _one(record: dict[str, Any], *fields: str) -> Any:
    present = [field for field in fields if field in record]
    if len(present) != 1:
        raise RecordError(f'需要且只能有 {fields} 之一：{record.get("id")!r}')
    return record[present[0]]


def _tags(record: dict[str, Any]) -> tuple[str, ...]:
    tags = record.get('tags', ())
    if not isinstance(tags, (list, tuple)):
        raise RecordError(f'标签应为数组：{record.get("id")!r}')
    return tuple(_name(tag, 'tag') for tag in tags)


def _by(record: dict[str, Any]) -> str | None:
    """主管字段在资料里叫 ``person``，在计划里叫 ``by``。"""
    if 'by' in record:
        return _name(record['by'], 'by')
    if 'person' in record:
        return _name(record['person'], 'person')
    return None


def _find(records: list[dict[str, Any]], record_id: str) -> dict[str, Any] | None:
    return next((record for record in records if record.get('id') == record_id), None)


@dataclass(frozen=True)
class Duty:
    """一段值班授权。``from`` 前的时刻不算，``until`` 起的时刻也不算。"""

    id: str
    person: str
    site: str
    start: float
    until: float | None
    tags: tuple[str, ...] = ()

    def active_at(self, now: float) -> bool:
        if now < self.start:
            return False
        return self.until is None or now < self.until


@dataclass(frozen=True)
class Revision:
    id: str
    plan: str
    revision: int
    author: str
    bins: dict[str, float]
    at: float
    tags: tuple[str, ...] = ()

    def covers(self, bin: str) -> bool:
        return self.bins.get(bin, 0) > 0


@dataclass(frozen=True)
class Workload:
    id: str
    site: str
    station: str
    bins: tuple[str, ...]
    active: bool
    replaces: str | None = None
    at: float | None = None
    tags: tuple[str, ...] = ()

    def usable_from(self, now: float) -> bool:
        return self.at is None or now >= self.at


@dataclass(frozen=True)
class ReceiptSeed:
    """既往已结算的领用，参与额度计算，但不再产生新的结算。"""

    id: str
    plan: str
    revision: int
    bin: str
    units: float
    station: str
    workload: str
    permit: str | None
    at: float


@dataclass(frozen=True)
class Dataset:
    duties: tuple[Duty, ...]
    revisions: tuple[Revision, ...]
    workloads: tuple[Workload, ...]
    receipts: tuple[ReceiptSeed, ...]

    def workload(self, workload_id: str) -> Workload | None:
        return next((item for item in self.workloads if item.id == workload_id), None)

    def revision(self, plan: str, number: int) -> Revision | None:
        return next((item for item in self.revisions
                     if item.plan == plan and item.revision == number), None)

    def revisions_for(self, plan: str) -> tuple[Revision, ...]:
        return tuple(sorted((item for item in self.revisions if item.plan == plan),
                            key=lambda item: item.revision))


def _duty(record: dict[str, Any]) -> Duty:
    if 'until' in record:
        until = _data(record['until'])
    elif 'to_minute' in record:
        until = _data(record['to_minute'])
    else:
        until = None
    duty = Duty(
        id=_name(record.get('id'), 'id'),
        person=_name(_one(record, 'person', 'by'), 'person'),
        site=_name(record.get('site'), 'site'),
        start=_data(_one(record, 'from_minute', 'from')),
        until=until,
        tags=_tags(record),
    )
    if duty.until is not None and duty.until <= duty.start:
        raise RecordError(f'结束时刻不晚于开始：{duty.id}')
    return duty


def _revision(record: dict[str, Any]) -> Revision:
    number = record.get('revision')
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise RecordError(f'修订号应为正整数：{record.get("id")!r}')
    raw = record.get('bins')
    if not isinstance(raw, dict) or not raw:
        raise RecordError(f'bins 应为非空对象：{record.get("id")!r}')
    return Revision(
        id=_name(record.get('id'), 'id'),
        plan=_name(record.get('plan'), 'plan'),
        revision=number,
        author=_name(_by(record), 'by'),
        bins={_name(bin, 'bin'): _units(amount) for bin, amount in raw.items()},
        at=_data(record.get('at')),
        tags=_tags(record),
    )


def _workload(record: dict[str, Any]) -> Workload:
    bins = record.get('bins')
    if not isinstance(bins, (list, tuple)) or not bins:
        raise RecordError(f'bins 应为非空数组：{record.get("id")!r}')
    active = record.get('active', True)
    if not isinstance(active, bool):
        raise RecordError(f'active 应为布尔值：{record.get("id")!r}')
    workload = Workload(
        id=_name(record.get('id'), 'id'),
        site=_name(record.get('site'), 'site'),
        station=_name(record.get('station'), 'station'),
        bins=tuple(_name(bin, 'bin') for bin in bins),
        active=active,
        replaces=_name(record['replaces'], 'replaces') if 'replaces' in record else None,
        at=_data(record['at']) if 'at' in record else None,
        tags=_tags(record),
    )
    if workload.replaces == workload.id:
        raise RecordError(f'设备不能替换自身：{workload.id}')
    return workload


def _seed(record: dict[str, Any]) -> ReceiptSeed:
    number = record.get('revision')
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise RecordError(f'修订号应为正整数：{record.get("id")!r}')
    permit = record.get('permit') or record.get('permit_id')
    return ReceiptSeed(
        id=_name(record.get('id'), 'id'),
        plan=_name(record.get('plan'), 'plan'),
        revision=number,
        bin=_name(record.get('bin'), 'bin'),
        units=_units(record.get('units')),
        station=_name(record.get('station'), 'station'),
        workload=_name(record.get('workload'), 'workload'),
        permit=_name(permit, 'permit') if permit is not None else None,
        at=_data(record.get('at')),
    )


def _load_array(path: Path, kind: str) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as error:
        raise RecordError(f'{path.name} 不是合法 JSON：{error}') from error
    if not isinstance(raw, list):
        raise RecordError(f'{path.name} 应为记录数组')
    seen: set[str] = set()
    for record in raw:
        if not isinstance(record, dict):
            raise RecordError(f'{path.name} 含非对象记录')
        name = record.get('id')
        if not isinstance(name, str) or not name or name in seen:
            raise RecordError(f'{path.name} 含无效或重复编号')
        seen.add(name)
    return raw


def load_dataset(directory: str | Path) -> Dataset:
    """从 ``approvals.json`` / ``workloads.json`` / ``receipts.json`` 读资料。

    字段形状决定记录种类：有 ``plan`` 且无 ``station`` 的是计划修订，
    有 ``station`` 但无 ``plan`` 的是设备工作负载，两者都有的是既往回执，
    都没有的是值班授权。
    """
    directory = Path(directory)
    approvals = _load_array(directory / 'approvals.json', 'approvals')
    workload_rows = _load_array(directory / 'workloads.json', 'workloads')
    receipt_rows = _load_array(directory / 'receipts.json', 'receipts')

    duties = [_duty(r) for r in approvals if 'plan' not in r and 'station' not in r]
    revisions = [_revision(r) for r in approvals if 'plan' in r and 'station' not in r]
    workload_rows += [r for r in approvals if 'plan' not in r and 'station' in r]
    seeds = ([_seed(r) for r in receipt_rows]
             + [_seed(r) for r in approvals if 'plan' in r and 'station' in r])

    dataset = Dataset(
        duties=tuple(duties),
        revisions=tuple(revisions),
        workloads=tuple(_workload(r) for r in workload_rows),
        receipts=tuple(seeds),
    )
    _check_references(dataset)
    return dataset


def _check_references(dataset: Dataset) -> None:
    for revision in dataset.revisions:
        if revision.author not in {duty.person for duty in dataset.duties}:
            raise RecordError(f'修订 {revision.id} 的批准人未登记')
    for seed in dataset.receipts:
        if dataset.revision(seed.plan, seed.revision) is None:
            raise RecordError(f'回执 {seed.id} 引用了不存在的修订 {seed.revision}')
        if dataset.workload(seed.workload) is None:
            raise RecordError(f'回执 {seed.id} 引用了不存在的设备 {seed.workload}')


def load_records(directory: str | Path) -> Dataset:
    return load_dataset(directory)
