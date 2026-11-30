"""合成资料上的本地领料授权服务。"""

from .records import (
    Dataset,
    Duty,
    ReceiptSeed,
    RecordError,
    Revision,
    Workload,
    load_dataset,
)
from .reasons import Denied, Domain, Rejection
from .service import AuthorizationService, Permit, Receipt

__all__ = [
    'AuthorizationService',
    'Dataset',
    'Denied',
    'Domain',
    'Duty',
    'Permit',
    'Receipt',
    'ReceiptSeed',
    'RecordError',
    'Rejection',
    'Revision',
    'Workload',
    'load_dataset',
]
