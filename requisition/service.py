"""本地授权服务：把每次实际领料归到发起人、执行设备与具体作业。

身份模型（三者互不替代）：

* 人员——发起、批准、经办、确认的人，靠值班授权和在场判断。
* 设备——代领的执行者，靠工作负载登记和岗位判断；同型号的另一台也不算同一位。
* 作业——限定哪一份计划、哪个修订、哪个料仓、多少数量。

一次领料要同时满足：主管在设备所在场当班、设备就是该工位登记的那一台、
数量落在当前修订的剩余额度内。许可签发后，只要原批准范围与当前作业版本
仍对得上就继续兑现；值班轮替不使许可整体作废，但新主管可接管未领部分。
设备不能审批，也不能顶替另一位执行者结算或确认。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .reasons import Denied, Domain
from .records import Dataset, Duty, ReceiptSeed, Revision, Workload

EPSILON = 1e-9


def _q(value: float) -> float:
    return round(float(value), 9)


def _amount(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Denied(Domain.SCOPE, 'bad_quantity', f'数量应为数字：{value!r}')
    if not math.isfinite(value) or value <= 0:
        raise Denied(Domain.SCOPE, 'empty_quantity', f'数量应大于 0：{value!r}')
    return float(value)


@dataclass
class Permit:
    """一份作业许可：绑定计划修订、工位、料仓、执行设备与批准人。"""

    id: str
    plan: str
    revision: int
    bin: str
    station: str
    workload: str
    issued_by: str
    duty: str
    limit: float
    at: float
    lease: str | None = None
    retired_at: float | None = None


@dataclass
class Lease:
    """维修换机时把旧设备未领的额度挂到接手设备名下，可再补发。"""

    id: str
    plan: str
    revision: int
    bin: str
    station: str
    previous_workload: str
    holder: str
    opened_by: str
    at: float
    permits: list[str] = field(default_factory=list)
    remaining: float | None = None


@dataclass
class Receipt:
    id: str
    permit: str
    plan: str
    revision: int
    bin: str
    units: float
    station: str
    workload: str
    at: float
    confirmed_by: str | None = None
    seed: bool = False


@dataclass
class Dispatch:
    """为计划剩余部分开出的新派工。"""

    permit: Permit
    revision: int
    units: float


class AuthorizationService:
    def __init__(self, dataset: Dataset):
        self.dataset = dataset
        self._permits: dict[str, Permit] = {}
        self._leases: dict[str, Lease] = {}
        self._reservations: dict[str, float] = {}
        self._receipts: dict[str, Receipt] = {}
        self._seeds: list[ReceiptSeed] = []
        self._load_seeds()

    # --------------------------------------------------------------- 初始资料
    def _load_seeds(self) -> None:
        for seed in self.dataset.receipts:
            if seed.id in self._receipts:
                raise ValueError(f'回执编号重复：{seed.id}')
            self._seeds.append(seed)
            self._receipts[seed.id] = Receipt(
                id=seed.id,
                permit=seed.permit or seed.id,
                plan=seed.plan,
                revision=seed.revision,
                bin=seed.bin,
                units=seed.units,
                station=seed.station,
                workload=seed.workload,
                at=seed.at,
                confirmed_by=None,
                seed=True,
            )

    @property
    def permits(self) -> tuple[Permit, ...]:
        return tuple(self._permits.values())

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        return tuple(item for item in self._receipts.values() if not item.seed)

    @property
    def leases(self) -> tuple[Lease, ...]:
        return tuple(self._leases.values())

    def permit(self, permit_id: str) -> Permit | None:
        return self._permits.get(permit_id)

    def receipt(self, receipt_id: str) -> Receipt | None:
        return self._receipts.get(receipt_id)

    # ------------------------------------------------------------- 时间与身份
    def _site_of(self, workload_id: str) -> str:
        workload = self.dataset.workload(workload_id)
        if workload is None:
            raise Denied(Domain.DEVICE, 'unknown_device',
                         f'设备 {workload_id} 未登记工作负载')
        return workload.site

    def _workload(self, workload_id: str, now: float) -> Workload:
        workload = self.dataset.workload(workload_id)
        if workload is None:
            raise Denied(Domain.DEVICE, 'unknown_device',
                         f'设备 {workload_id} 未登记工作负载')
        if not workload.active:
            raise Denied(Domain.DEVICE, 'inactive_device', f'设备 {workload_id} 已停用')
        if not workload.usable_from(now):
            raise Denied(Domain.DEVICE, 'not_in_service',
                         f'设备 {workload_id} 在 {now:g} 尚未投用')
        return workload

    def _current_workload(self, workload_id: str, now: float) -> Workload:
        """被替代的设备不再作为执行者；接手设备须已投用。"""
        workload = self._workload(workload_id, now)
        for other in self.dataset.workloads:
            if other.replaces == workload_id and other.active and other.usable_from(now):
                raise Denied(Domain.DEVICE, 'replaced_device',
                             f'设备 {workload_id} 已由 {other.id} 接手')
        return workload

    def _duty_for(self, person: str, site: str, now: float) -> Duty | None:
        active = [duty for duty in self.dataset.duties
                  if duty.person == person and duty.site == site and duty.active_at(now)]
        return max(active, key=lambda duty: duty.start, default=None)

    def _require_person(self, person: str, site: str, now: float, what: str) -> Duty:
        if person in {item.id for item in self.dataset.workloads}:
            raise Denied(Domain.DEVICE, 'device_cannot_act',
                         f'{what}不能由设备 {person} 承担')
        duty = self._duty_for(person, site, now)
        if duty is None:
            raise Denied(Domain.PERSON, 'not_on_duty',
                         f'{what} {person} 在 {now:g} 于 {site} 没有有效值班')
        return duty

    # ------------------------------------------------------------- 计划与范围
    def _revision(self, plan: str, number: int) -> Revision:
        revision = self.dataset.revision(plan, number)
        if revision is None:
            raise Denied(Domain.SCOPE, 'unknown_revision',
                         f'计划 {plan} 没有修订 {number}')
        return revision

    def _latest(self, plan: str, now: float | None = None) -> Revision:
        """当前作业版本：在 ``now`` 已生效的最新修订；不给时间则取最新登记。"""
        revisions = self.dataset.revisions_for(plan)
        if not revisions:
            raise Denied(Domain.SCOPE, 'unknown_plan', f'计划 {plan} 没有批准或修订')
        if now is not None:
            revisions = tuple(item for item in revisions if item.at <= now + EPSILON)
            if not revisions:
                raise Denied(Domain.SCOPE, 'plan_not_effective',
                             f'计划 {plan} 在 {now:g} 尚无生效的批准或修订')
        return revisions[-1]

    def _check_scope(self, plan: str, revision: int, bin: str,
                     units: float, now: float, permit: Permit | None = None) -> Revision:
        """原批准范围 + 当前作业版本。旧许可只在这里停止兑现。"""
        if permit is not None and permit.retired_at is not None and now >= permit.retired_at:
            raise Denied(Domain.SCOPE, 'permit_retired',
                         f'许可 {permit.id} 已于 {permit.retired_at:g} 停止兑现')
        approved = self._revision(plan, revision)
        if now < approved.at - EPSILON:
            raise Denied(Domain.SCOPE, 'revision_not_effective',
                         f'修订 {approved.revision} 在 {approved.at:g} 才生效')
        current = self._latest(plan, now)
        if current.revision != approved.revision:
            raise Denied(Domain.SCOPE, 'revision_superseded',
                         f'许可属于修订 {approved.revision}，当前为 {current.revision}')
        if not current.covers(bin):
            raise Denied(Domain.SCOPE, 'bin_withdrawn',
                         f'修订 {current.revision} 不再包含料仓 {bin}')
        if units > current.bins[bin] + EPSILON:
            raise Denied(Domain.SCOPE, 'quantity_above_revision',
                         f'数量 {units:g} 超过修订 {current.revision} 的 '
                         f'{current.bins[bin]:g}')
        return current

    # --------------------------------------------------------------- 额度核算
    def _consumed(self, plan: str, bin: str) -> float:
        """已领出的数量：既有回执 + 本次结算，跨修订累计，始终计在同一计划下。"""
        total = sum(seed.units for seed in self._seeds
                    if seed.plan == plan and seed.bin == bin)
        total += sum(item.units for item in self._receipts.values()
                     if not item.seed and item.plan == plan and item.bin == bin)
        return total

    def _remaining(self, plan: str, revision: int, bin: str) -> float:
        """该修订上尚未领出的数量。

        已领出的跨修订累计（旧回执仍占着同一计划），而许可额度只有最新修订
        会重新明确；因此剩余量对所有仍可兑现的派工都是同一个数，谁先结算谁
        占用。另有一笔许可已按本许可结算时，它的额度已计入 ``consumed``。
        """
        limit = self._revision(plan, revision).bins.get(bin, 0.0)
        return limit - self._consumed(plan, bin)

    def _outstanding(self, plan: str, revision: int, bin: str) -> float:
        """本修订上尚未结算的有效派工额度，仅用于展示占用情况。"""
        return sum(
            limit for permit_id, limit in self._reservations.items()
            if (self._permits[permit_id].plan, self._permits[permit_id].revision,
                self._permits[permit_id].bin) == (plan, revision, bin)
        )

    def quota(self, plan: str, bin: str, revision: int | None = None,
              now: float | None = None) -> dict[str, float]:
        target = self._revision(plan, revision) if revision is not None else self._latest(plan, now)
        if now is not None and target.at > now + EPSILON:
            raise Denied(Domain.SCOPE, 'revision_not_effective',
                         f'修订 {target.revision} 在 {target.at:g} 才生效')
        outstanding = self._outstanding(plan, target.revision, bin)
        remaining = self._remaining(plan, target.revision, bin)
        return {
            'revision': float(target.revision),
            'limit': _q(target.bins.get(bin, 0.0)),
            'consumed': _q(self._consumed(plan, bin)),
            'outstanding': _q(outstanding),
            # 剩余量被多个有效派工同时盯上时，能覆盖的只有一个。
            'remaining': _q(remaining),
        }

    # --------------------------------------------------------------- 签发许可
    def _next_permit_id(self) -> str:
        number = len(self._permits) + 1
        while f'permit-{number}' in self._permits:
            number += 1
        return f'permit-{number}'

    def _issue(self, *, plan: str, revision: int, bin: str, station: str,
               workload: str, supervisor: str, units: float, now: float,
               lease: Lease | None = None) -> Permit:
        units = _amount(units)
        target = self._revision(plan, revision)
        if target.revision != self._latest(plan, now).revision:
            raise Denied(Domain.SCOPE, 'revision_superseded',
                         f'只能按当前修订 {self._latest(plan, now).revision} 签发，'
                         f'请求的是 {target.revision}')
        if not target.covers(bin):
            raise Denied(Domain.SCOPE, 'bin_not_approved',
                         f'修订 {target.revision} 不含料仓 {bin}')

        device = self._current_workload(workload, now)
        duty = self._require_person(supervisor, device.site, now, '主管')
        if device.station != station:
            raise Denied(Domain.DEVICE, 'station_mismatch',
                         f'设备 {workload} 登记在 {device.station}，不是 {station}')
        if bin not in device.bins:
            raise Denied(Domain.DEVICE, 'bin_not_registered',
                         f'设备 {workload} 没有登记料仓 {bin}')

        self._check_scope(plan, revision, bin, units, now)
        available = self._remaining(plan, revision, bin)
        if units > available + EPSILON:
            raise Denied(Domain.QUOTA, 'insufficient_quota',
                         f'计划 {plan} 料仓 {bin} 修订 {revision} 仅剩 '
                         f'{_q(available):g}，不能派工 {units:g}')

        permit = Permit(
            id=self._next_permit_id(),
            plan=plan,
            revision=revision,
            bin=bin,
            station=station,
            workload=workload,
            issued_by=supervisor,
            duty=duty.id,
            limit=_q(units),
            at=now,
            lease=lease.id if lease is not None else None,
        )
        self._permits[permit.id] = permit
        self._reservations[permit.id] = permit.limit
        if lease is not None:
            lease.permits.append(permit.id)
        return permit

    def request_permit(self, *, plan: str, revision: int, bin: str, station: str,
                       workload: str, supervisor: str, units: float,
                       now: float) -> Permit:
        """生产主管选定一笔配料，让登记在该工位上的设备代领。"""
        return self._issue(plan=plan, revision=revision, bin=bin, station=station,
                           workload=workload, supervisor=supervisor,
                           units=units, now=now)

    # ----------------------------------------------------------------- 结算
    def _receipt_for(self, permit_id: str) -> Receipt | None:
        return next((item for item in self._receipts.values()
                     if not item.seed and item.permit == permit_id), None)

    def settle(self, permit_id: str, units: float, at: float,
               receipt_id: str | None = None,
               executor: str | None = None) -> Receipt:
        """设备上报实际领用。一个许可最多结算一次有效领用；重试找回原结果。"""
        permit = self._permits.get(permit_id)
        if permit is None:
            raise Denied(Domain.SCOPE, 'unknown_permit', f'许可 {permit_id} 不存在')
        if executor is not None and executor != permit.workload:
            raise Denied(Domain.DEVICE, 'wrong_executor',
                         f'许可 {permit_id} 的执行者是 {permit.workload}，不是 {executor}')

        previous = self._receipt_for(permit_id)
        if previous is not None:
            if abs(previous.units - float(units)) > EPSILON:
                raise Denied(Domain.SCOPE, 'settlement_conflict',
                             f'许可 {permit_id} 已按 {previous.units:g} 结算，'
                             f'不能改为 {units:g}')
            return previous

        units = _amount(units)
        if at < permit.at - EPSILON:
            raise Denied(Domain.SCOPE, 'before_permit', '结算早于许可签发')
        self._check_scope(permit.plan, permit.revision, permit.bin, units, at,
                          permit=permit)
        self._require_person(permit.issued_by, self._site_of(permit.workload), at,
                             '批准人')
        if units > permit.limit + EPSILON:
            raise Denied(Domain.QUOTA, 'above_permit',
                         f'许可 {permit.id} 上限 {permit.limit:g}，不能领 {units:g}')
        device = self._current_workload(permit.workload, at)
        if device.station != permit.station:
            raise Denied(Domain.DEVICE, 'station_mismatch', '设备与作业工位不符')

        available = self._remaining(permit.plan, permit.revision, permit.bin)
        if units > available + EPSILON:
            raise Denied(Domain.QUOTA, 'insufficient_quota',
                         f'计划 {permit.plan} 料仓 {permit.bin} 修订 '
                         f'{permit.revision} 仅剩 {_q(available):g}，不能覆盖 {units:g}')

        name = receipt_id or f'rcpt-{len(self._receipts) + 1}'
        if name in self._receipts:
            raise Denied(Domain.SCOPE, 'receipt_exists', f'回执编号已存在：{name}')
        receipt = Receipt(
            id=name,
            permit=permit.id,
            plan=permit.plan,
            revision=permit.revision,
            bin=permit.bin,
            units=_q(units),
            station=permit.station,
            workload=permit.workload,
            at=at,
        )
        self._receipts[name] = receipt
        self._reservations.pop(permit.id, None)
        return receipt

    # ------------------------------------------------------------- 车间回执
    def confirm(self, receipt_id: str, *, station: str, person: str, at: float,
                executor: str | None = None) -> Receipt:
        """车间回执只确认本工位；设备、他人、前一执行者都不能代确认。"""
        receipt = self._receipts.get(receipt_id)
        if receipt is None:
            raise Denied(Domain.SCOPE, 'unknown_receipt', f'回执 {receipt_id} 不存在')
        if receipt.seed:
            raise Denied(Domain.SCOPE, 'receipt_archived',
                         f'回执 {receipt_id} 是既往资料，不再补确认')
        if station != receipt.station:
            raise Denied(Domain.DEVICE, 'wrong_station',
                         f'回执属于 {receipt.station}，不是 {station}')
        if executor is not None and executor != receipt.workload:
            raise Denied(Domain.DEVICE, 'wrong_executor',
                         f'回执的执行者是 {receipt.workload}，不是 {executor}')
        device = self.dataset.workload(receipt.workload)
        if device is None:
            raise Denied(Domain.DEVICE, 'unknown_device',
                         f'回执设备 {receipt.workload} 未登记')
        if device.station != station:
            raise Denied(Domain.DEVICE, 'wrong_station',
                         f'设备 {device.id} 登记在 {device.station}，不是 {station}')
        self._require_person(person, device.site, at, '确认人')
        if receipt.confirmed_by is not None:
            if receipt.confirmed_by == person:
                raise Denied(Domain.PERSON, 'already_confirmed',
                             f'回执 {receipt_id} 已由 {person} 确认，不能重复确认')
            raise Denied(Domain.PERSON, 'already_confirmed',
                         f'回执 {receipt_id} 已由 {receipt.confirmed_by} 确认')
        receipt.confirmed_by = person
        return receipt

    # ----------------------------------------------------- 值班轮替与接管
    def takeover(self, permit_id: str, *, person: str, now: float) -> Permit:
        """轮替后的主管接管未领部分；许可是否还能兑现仍按范围和修订核查。"""
        permit = self._permits.get(permit_id)
        if permit is None:
            raise Denied(Domain.SCOPE, 'unknown_permit', f'许可 {permit_id} 不存在')
        if self._receipt_for(permit_id) is not None:
            raise Denied(Domain.SCOPE, 'permit_settled', f'许可 {permit_id} 已结算')
        if permit.retired_at is not None:
            raise Denied(Domain.SCOPE, 'permit_retired', f'许可 {permit_id} 已停止兑现')
        self._check_scope(permit.plan, permit.revision, permit.bin, permit.limit, now,
                          permit=permit)
        duty = self._require_person(person, self._site_of(permit.workload), now, '接管人')
        permit.issued_by = person
        permit.duty = duty.id
        return permit

    # --------------------------------------------------------- 维修换机
    def release(self, permit_id: str, *, person: str, to_workload: str,
                now: float) -> Lease:
        """维修换机：经办人把旧设备未领的额度挂到接手设备名下。

        旧许可的修订可能已被替代，这正是需要换机补发的原因；因此这里按当前
        修订核查剩余范围，而不是要求旧许可仍可兑现。
        """
        permit = self._permits.get(permit_id)
        if permit is None:
            raise Denied(Domain.SCOPE, 'unknown_permit', f'许可 {permit_id} 不存在')
        if self._receipt_for(permit_id) is not None:
            raise Denied(Domain.SCOPE, 'permit_settled', f'许可 {permit_id} 已结算')
        if permit.retired_at is not None:
            raise Denied(Domain.SCOPE, 'permit_retired', f'许可 {permit_id} 已停止兑现')
        if to_workload == permit.workload:
            raise Denied(Domain.DEVICE, 'same_device', '接手设备与原设备相同')
        site = self._site_of(permit.workload)
        self._require_person(person, site, now, '经办人')
        replacement = self._current_workload(to_workload, now)
        if replacement.site != site:
            raise Denied(Domain.DEVICE, 'site_mismatch', '接手设备与作业不在同一场')
        if replacement.station != permit.station:
            raise Denied(Domain.DEVICE, 'station_mismatch',
                         f'接手设备 {to_workload} 不在工位 {permit.station}')
        if permit.bin not in replacement.bins:
            raise Denied(Domain.DEVICE, 'bin_not_registered',
                         f'接手设备 {to_workload} 没有登记料仓 {permit.bin}')
        current = self._latest(permit.plan, now)
        if not current.covers(permit.bin):
            raise Denied(Domain.SCOPE, 'bin_withdrawn',
                         f'修订 {current.revision} 不再包含料仓 {permit.bin}')

        permit.retired_at = now
        self._reservations.pop(permit.id, None)
        lease = self._leases.get(permit.id)
        if lease is None:
            lease = Lease(
                id=f'lease-{len(self._leases) + 1}',
                plan=permit.plan,
                revision=current.revision,
                bin=permit.bin,
                station=permit.station,
                previous_workload=permit.workload,
                holder=to_workload,
                opened_by=person,
                at=now,
                remaining=permit.limit,
            )
            self._leases[permit.id] = lease
        else:
            lease.previous_workload = permit.workload
            lease.holder = to_workload
            lease.opened_by = person
            lease.revision = current.revision
        return lease

    def reissue(self, lease_id: str, *, supervisor: str, now: float,
                units: float | None = None) -> Permit:
        """补发作业资格给接手设备；补发后旧执行者不能再碰这笔作业。

        未指定数量时按旧许可上尚未领出的部分补发。
        """
        lease = next((item for item in self._leases.values() if item.id == lease_id), None)
        if lease is None:
            raise Denied(Domain.SCOPE, 'unknown_lease', f'租约 {lease_id} 不存在')
        for permit_id in lease.permits:
            live = self._permits[permit_id]
            if live.retired_at is None and self._receipt_for(permit_id) is None:
                raise Denied(Domain.SCOPE, 'lease_outstanding',
                             f'租约 {lease_id} 已有未结的补发 {permit_id}')
        if units is None:
            units = lease.remaining
        if units is None:
            raise Denied(Domain.SCOPE, 'empty_quantity', '租约没有可补发的数量')
        current = self._latest(lease.plan, now)
        permit = self._issue(
            plan=lease.plan, revision=current.revision, bin=lease.bin,
            station=lease.station, workload=lease.holder,
            supervisor=supervisor, units=units, now=now, lease=lease,
        )
        lease.revision = current.revision
        lease.remaining = max(0.0, (lease.remaining or 0.0) - permit.limit)
        return permit

    # ------------------------------------------------------------- 库管核对
    def reconcile(self, plan: str, bin: str, revision: int | None = None,
                  now: float | None = None) -> dict:
        """按料仓核对本次领用占了哪个版本的额度。

        每个版本列它自己的限额与该版本回执。已领量是跨修订累计的，所以只有
        当前修订的 ``remaining`` 表示整个计划还剩多少；历史版本只作追溯，
        不给剩余量，避免把后续修订的领用扣到旧版本上。
        """
        target = self._revision(plan, revision) if revision is not None else self._latest(plan, now)
        versions = []
        for item in self.dataset.revisions_for(plan):
            receipts = sum(
                seed.units for seed in self._seeds
                if seed.plan == plan and seed.bin == bin and seed.revision == item.revision
            ) + sum(
                receipt.units for receipt in self._receipts.values()
                if not receipt.seed and receipt.plan == plan and receipt.bin == bin
                and receipt.revision == item.revision
            )
            current = item.revision == target.revision
            versions.append({
                'revision': item.revision,
                'limit': _q(item.bins.get(bin, 0.0)),
                'receipts': _q(receipts),
                'reserved': _q(self._outstanding(plan, item.revision, bin)),
                'remaining': _q(self._remaining(plan, item.revision, bin)) if current else None,
                'current': current,
            })
        return {
            'plan': plan,
            'bin': bin,
            'current_revision': target.revision,
            'versions': versions,
            'consumed': _q(self._consumed(plan, bin)),
            'remaining': _q(self._remaining(plan, target.revision, bin)),
        }

    def dispatch_remaining(self, plan: str, bin: str, *, station: str, workload: str,
                           supervisor: str, now: float,
                           revision: int | None = None) -> Dispatch:
        """为剩余部分开新派工；只开得出真正能覆盖的额度。"""
        target = self._revision(plan, revision) if revision is not None else self._latest(plan, now)
        if target.revision != self._latest(plan, now).revision:
            raise Denied(Domain.SCOPE, 'revision_superseded',
                         f'只能按当前修订派工，请求的是 {target.revision}')
        if not target.covers(bin):
            raise Denied(Domain.SCOPE, 'bin_not_approved',
                         f'修订 {target.revision} 不含料仓 {bin}')
        remaining = self._remaining(plan, target.revision, bin)
        if remaining <= EPSILON:
            raise Denied(Domain.QUOTA, 'nothing_remaining',
                         f'计划 {plan} 料仓 {bin} 已无可用额度')
        permit = self._issue(
            plan=plan, revision=target.revision, bin=bin, station=station,
            workload=workload, supervisor=supervisor, units=remaining, now=now,
        )
        return Dispatch(permit=permit, revision=target.revision,
                        units=_q(remaining))

    def blockage(self, permit_id: str, now: float) -> dict | None:
        """追查一次领用被什么挡住：人、设备还是作业范围；能兑现则返回 None。"""
        permit = self._permits.get(permit_id)
        if permit is None:
            return Denied(Domain.SCOPE, 'unknown_permit',
                          f'许可 {permit_id} 不存在').rejection.as_dict()
        if self._receipt_for(permit_id) is not None:
            return None
        checks = (
            lambda: self._check_scope(permit.plan, permit.revision, permit.bin,
                                      permit.limit, now, permit=permit),
            lambda: self._current_workload(permit.workload, now),
        )
        for check in checks:
            try:
                check()
            except Denied as error:
                return error.rejection.as_dict()
        site = self._site_of(permit.workload)
        if self._duty_for(permit.issued_by, site, now) is None:
            return Denied(Domain.PERSON, 'supervisor_absent',
                          f'主管 {permit.issued_by} 在 {now:g} 不在 {site} 值班'
                          ).rejection.as_dict()
        remaining = self._remaining(permit.plan, permit.revision, permit.bin)
        if permit.limit > remaining + EPSILON:
            return Denied(Domain.QUOTA, 'insufficient_quota',
                          f'剩余 {_q(remaining):g} 不足以覆盖许可的 '
                          f'{permit.limit:g}，已被其他有效派工先行占用'
                          ).rejection.as_dict()
        return None
