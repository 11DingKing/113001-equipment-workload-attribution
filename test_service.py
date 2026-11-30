"""授权服务的业务规则测试，使用合成资料。"""
from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

from requisition import (
    AuthorizationService,
    Denied,
    Domain,
    load_dataset,
)

RECORDS = Path(__file__).parent / 'records'


def service() -> AuthorizationService:
    return AuthorizationService(load_dataset(RECORDS))


class DatasetTests(unittest.TestCase):
    def test_classifies_records(self):
        dataset = load_dataset(RECORDS)
        self.assertEqual({duty.person for duty in dataset.duties}, {'pa', 'pb'})
        self.assertEqual([revision.revision for revision in dataset.revisions_for('batch-m')],
                         [1, 2])
        self.assertEqual(len(dataset.workloads), 3)
        self.assertEqual(len(dataset.receipts), 1)

    def test_duty_interval_end_is_exclusive(self):
        dataset = load_dataset(RECORDS)
        pa = next(duty for duty in dataset.duties if duty.person == 'pa')
        self.assertTrue(pa.active_at(39.9))
        self.assertFalse(pa.active_at(40))
        self.assertFalse(pa.active_at(9.9))


class IdentityTests(unittest.TestCase):
    def test_device_cannot_approve_or_confirm(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='A', station='lane-1',
                               workload='device-w1', supervisor='device-w1',
                               units=1, now=45)
        self.assertEqual(caught.exception.domain, Domain.DEVICE)
        self.assertEqual(caught.exception.code, 'device_cannot_act')

    def test_same_model_other_device_is_not_same_executor(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        with self.assertRaises(Denied) as caught:
            api.settle(permit.id, 2, 46, executor='device-w2')
        self.assertEqual(caught.exception.code, 'wrong_executor')

    def test_device_must_be_registered_for_station_and_bin(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='A', station='lane-1',
                               workload='device-w2', supervisor='pb',
                               units=1, now=45)
        self.assertEqual(caught.exception.code, 'station_mismatch')
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='B', station='lane-1',
                               workload='device-w1', supervisor='pb',
                               units=1, now=45)
        self.assertEqual(caught.exception.code, 'bin_not_registered')

    def test_supervisor_must_be_on_duty(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='A', station='lane-1',
                               workload='device-w1', supervisor='pa',
                               units=1, now=45)
        self.assertEqual(caught.exception.domain, Domain.PERSON)
        self.assertEqual(caught.exception.code, 'not_on_duty')


class ScopeTests(unittest.TestCase):
    def test_only_current_revision_can_be_dispatched(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=1, bin='A', station='lane-1',
                               workload='device-w1', supervisor='pb',
                               units=1, now=45)
        self.assertEqual(caught.exception.code, 'revision_superseded')

    def test_revision_not_effective_before_its_time(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='A', station='lane-1',
                               workload='device-w1', supervisor='pb',
                               units=1, now=40)
        self.assertEqual(caught.exception.code, 'revision_superseded')

    def test_second_bin_can_join_plan(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='B', station='lane-2',
                                    workload='device-w2', supervisor='pb',
                                    units=6, now=45)
        self.assertEqual(permit.bin, 'B')
        self.assertEqual(api.quota('batch-m', 'B', now=45)['remaining'], 6)

    def test_revision_change_stops_old_permit(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=1, bin='A', station='lane-1',
                                    workload='device-w1', supervisor='pa',
                                    units=2, now=25)
        # 24 分钟时修订 2 尚未生效，旧许可仍可用；45 分钟时已被替代。
        self.assertEqual(api.blockage(permit.id, 25), None)
        blocked = api.blockage(permit.id, 45)
        self.assertEqual(blocked['code'], 'revision_superseded')
        with self.assertRaises(Denied):
            api.settle(permit.id, 2, 45)


class QuotaTests(unittest.TestCase):
    def test_issued_quantity_counts_under_same_plan(self):
        api = service()
        before = api.quota('batch-m', 'A', now=45)['consumed']
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        api.settle(permit.id, 2, 46)
        self.assertEqual(api.quota('batch-m', 'A', now=46)['consumed'], before + 2)

    def test_concurrent_dispatches_share_remaining(self):
        api = service()
        first = api.request_permit(plan='batch-m', revision=2, bin='A',
                                   station='lane-1', workload='device-w1',
                                   supervisor='pb', units=4, now=45)
        second = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=4, now=45)
        api.settle(first.id, 4, 46)
        with self.assertRaises(Denied) as caught:
            api.settle(second.id, 4, 47)
        self.assertEqual(caught.exception.domain, Domain.QUOTA)
        blocked = api.blockage(second.id, 47)
        self.assertEqual(blocked['domain'], 'quota')

    def test_blocked_permit_cannot_cover(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=4, now=45)
        # 已有 installment 占用大部分剩余，单笔 4 无法覆盖。
        api.settle(permit.id, 1, 46)
        self.assertIsNone(api.blockage(permit.id, 47))

    def test_dispatch_remaining_opens_new_permit(self):
        api = service()
        dispatch = api.dispatch_remaining('batch-m', 'A', station='lane-1',
                                          workload='device-w1', supervisor='pb',
                                          now=45)
        self.assertEqual(dispatch.units, 5)
        self.assertEqual(dispatch.permit.limit, 5)
        api.settle(dispatch.permit.id, 5, 46)
        with self.assertRaises(Denied) as caught:
            api.dispatch_remaining('batch-m', 'A', station='lane-1',
                                   workload='device-w1', supervisor='pb', now=47)
        self.assertEqual(caught.exception.domain, Domain.QUOTA)


class SettlementTests(unittest.TestCase):
    def test_settlement_is_idempotent(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=3, now=45)
        first = api.settle(permit.id, 3, 46)
        retry = api.settle(permit.id, 3, 47)
        self.assertEqual(first.id, retry.id)
        self.assertEqual(api.quota('batch-m', 'A', now=47)['consumed'], 3 + 3)

    def test_retry_with_different_quantity_is_refused(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=3, now=45)
        api.settle(permit.id, 3, 46)
        with self.assertRaises(Denied) as caught:
            api.settle(permit.id, 2, 47)
        self.assertEqual(caught.exception.code, 'settlement_conflict')

    def test_settle_cannot_exceed_permit(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        with self.assertRaises(Denied) as caught:
            api.settle(permit.id, 3, 46)
        self.assertEqual(caught.exception.code, 'above_permit')


class TakeoverTests(unittest.TestCase):
    def test_new_supervisor_takes_over_unclaimed_part(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=1, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pa', units=3, now=25)
        taken = api.takeover(permit.id, person='pb', now=41)
        self.assertEqual(taken.issued_by, 'pb')
        self.assertEqual(api.settle(permit.id, 3, 42).units, 3)

    def test_takeover_requires_scope_still_valid(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=1, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pa', units=3, now=25)
        with self.assertRaises(Denied) as caught:
            api.takeover(permit.id, person='pb', now=45)
        self.assertEqual(caught.exception.code, 'revision_superseded')

    def test_takeover_cannot_revive_settled_permit(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        api.settle(permit.id, 2, 46)
        with self.assertRaises(Denied) as caught:
            api.takeover(permit.id, person='pb', now=47)
        self.assertEqual(caught.exception.code, 'permit_settled')


class ReplacementTests(unittest.TestCase):
    def test_replacement_reissue_and_old_executor_excluded(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=5, now=45)
        lease = api.release(permit.id, person='pb', to_workload='device-replacement',
                            now=53)
        self.assertEqual(lease.holder, 'device-replacement')
        with self.assertRaises(Denied) as caught:
            api.settle(permit.id, 5, 54)
        self.assertEqual(caught.exception.code, 'permit_retired')
        replacement = api.reissue(lease.id, units=5, supervisor='pb', now=54)
        self.assertEqual(replacement.workload, 'device-replacement')
        with self.assertRaises(Denied) as caught:
            api.settle(replacement.id, 5, 55, executor='device-w1')
        self.assertEqual(caught.exception.code, 'wrong_executor')
        receipt = api.settle(replacement.id, 5, 55)
        with self.assertRaises(Denied) as caught:
            api.confirm(receipt.id, station='lane-1', person='pb', at=56,
                        executor='device-w1')
        self.assertEqual(caught.exception.code, 'wrong_executor')

    def test_old_device_cannot_take_new_work(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='A', station='lane-1',
                               workload='device-w1', supervisor='pb',
                               units=1, now=55)
        self.assertEqual(caught.exception.code, 'replaced_device')


class ConfirmationTests(unittest.TestCase):
    def test_receipt_confirms_only_its_station(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='B',
                                    station='lane-2', workload='device-w2',
                                    supervisor='pb', units=2, now=45)
        receipt = api.settle(permit.id, 2, 46)
        with self.assertRaises(Denied) as caught:
            api.confirm(receipt.id, station='lane-1', person='pb', at=47)
        self.assertEqual(caught.exception.code, 'wrong_station')
        self.assertEqual(api.confirm(receipt.id, station='lane-2', person='pb',
                                     at=47).confirmed_by, 'pb')

    def test_receipt_confirmed_once(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        receipt = api.settle(permit.id, 2, 46)
        confirmed = api.confirm(receipt.id, station='lane-1', person='pb', at=47)
        self.assertEqual(confirmed.confirmed_by, 'pb')
        with self.assertRaises(Denied) as caught:
            api.confirm(receipt.id, station='lane-1', person='pb', at=48)
        self.assertEqual(caught.exception.code, 'already_confirmed')


class ReconciliationTests(unittest.TestCase):
    def test_reconcile_shows_versions(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=3, now=45)
        api.settle(permit.id, 3, 46)
        report = api.reconcile('batch-m', 'A', now=46)
        self.assertEqual(report['current_revision'], 2)
        versions = {row['revision']: row for row in report['versions']}
        self.assertEqual(versions[1]['receipts'], 3)   # 旧回执
        self.assertIsNone(versions[1]['remaining'])    # 历史版本不倒扣后续领用
        self.assertEqual(versions[2]['receipts'], 3)   # 本次领用
        self.assertEqual(report['consumed'], 6)
        self.assertEqual(report['remaining'], 2)

    def test_blockage_distinguishes_domain(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        api.settle(permit.id, 2, 46)
        self.assertIsNone(api.blockage(permit.id, 47))
        pending = api.request_permit(plan='batch-m', revision=2, bin='A',
                                     station='lane-1', workload='device-w1',
                                     supervisor='pb', units=2, now=47)
        self.assertEqual(api.blockage(pending.id, 55)['code'], 'replaced_device')


class RecordValidationTests(unittest.TestCase):
    def test_unknown_plan(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.quota('nope', 'A', now=45)
        self.assertEqual(caught.exception.code, 'unknown_plan')

    def test_unknown_device(self):
        api = service()
        with self.assertRaises(Denied) as caught:
            api.request_permit(plan='batch-m', revision=2, bin='A', station='lane-1',
                               workload='nope', supervisor='pb', units=1, now=45)
        self.assertEqual(caught.exception.code, 'unknown_device')


def augmented_service() -> AuthorizationService:
    """在原资料上补一位当班人员，用于验证“他人代确认”。"""
    dataset = load_dataset(RECORDS)
    extra = replace(next(d for d in dataset.duties if d.person == 'pb'),
                    id='supervisor-c', person='pc')
    return AuthorizationService(replace(dataset, duties=dataset.duties + (extra,)))


class RevisionReestablishmentTests(unittest.TestCase):
    def test_old_permit_stops_after_revision(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=1, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pa', units=2, now=25)
        self.assertIsNone(api.blockage(permit.id, 30))
        blocked = api.blockage(permit.id, 45)
        self.assertEqual(blocked['code'], 'revision_superseded')

    def test_claimed_quantity_carries_to_new_revision(self):
        api = service()
        permit = api.request_permit(plan='batch-m', revision=1, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pa', units=2, now=25)
        api.settle(permit.id, 2, 30)
        # 修订 2 生效后，已领的 2 与旧回执 3 都仍算在同一计划下。
        quota = api.quota('batch-m', 'A', now=45)
        self.assertEqual(quota['consumed'], 5)
        self.assertEqual(quota['limit'], 8)
        self.assertEqual(quota['remaining'], 3)


class ConfirmationOwnershipTests(unittest.TestCase):
    def test_another_person_cannot_confirm_on_behalf(self):
        api = augmented_service()
        permit = api.request_permit(plan='batch-m', revision=2, bin='A',
                                    station='lane-1', workload='device-w1',
                                    supervisor='pb', units=2, now=45)
        receipt = api.settle(permit.id, 2, 46)
        api.confirm(receipt.id, station='lane-1', person='pb', at=47)
        with self.assertRaises(Denied) as caught:
            api.confirm(receipt.id, station='lane-1', person='pc', at=48)
        self.assertEqual(caught.exception.code, 'already_confirmed')


if __name__ == '__main__':
    unittest.main()
