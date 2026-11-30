"""拒绝原因：区分是人、设备、作业范围还是额度挡住了领用。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Domain(str, Enum):
    """受阻的责任域。

    ``quota`` 单独列出，便于库管在看到剩余不足时直接定位为额度问题；
    它仍属于计划范围之内，``section`` 把它归到 ``scope``。
    """

    PERSON = 'person'
    DEVICE = 'device'
    SCOPE = 'scope'
    QUOTA = 'quota'

    @property
    def section(self) -> str:
        return 'scope' if self is Domain.QUOTA else self.value


@dataclass(frozen=True)
class Rejection:
    domain: Domain
    code: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {
            'domain': self.domain.value,
            'section': self.domain.section,
            'code': self.code,
            'detail': self.detail,
        }


class Denied(Exception):
    """业务规则拒绝一次授权、结算、补发或确认。"""

    def __init__(self, domain: Domain | str, code: str, detail: str):
        self.rejection = Rejection(Domain(domain), code, detail)
        super().__init__(f'[{self.rejection.domain.value}:{code}] {detail}')

    @property
    def domain(self) -> Domain:
        return self.rejection.domain

    @property
    def code(self) -> str:
        return self.rejection.code

    @property
    def detail(self) -> str:
        return self.rejection.detail
