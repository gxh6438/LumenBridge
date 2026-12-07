"""集群模块：多服 v2（Gateway / Member 集群架构，设计文档 §2）。

- ``standalone``（默认）：本包不被启用，单服路径零改动；
- ``gateway``：ClusterGateway —— 内部总线服务端，持有成员表并扇出事件；
- ``member``：ClusterMember —— 内部总线客户端，仅连 Gateway，不配 QQ 凭据。
"""

from __future__ import annotations

from .auth import (
    AuthThrottle,
    generate_token,
    hash_token,
    is_valid_plaintext_token,
    is_valid_stored_hash,
    token_matches,
)
from .gateway import ClusterGateway
from .member import ClusterMember
from .protocol import (
    PROTOCOL_VERSION,
    DedupLRU,
    ProtocolError,
    decode,
    encode,
)
from .query import ClusterQueryCoordinator
from .relay import ClusterMemberHub, ClusterRelayAdapter
from .router import COMMAND_RECEIPT_TIMEOUT, ClusterCommandRouter

__all__ = [
    "AuthThrottle",
    "COMMAND_RECEIPT_TIMEOUT",
    "ClusterCommandRouter",
    "ClusterGateway",
    "ClusterMember",
    "ClusterMemberHub",
    "ClusterQueryCoordinator",
    "ClusterRelayAdapter",
    "DedupLRU",
    "PROTOCOL_VERSION",
    "ProtocolError",
    "decode",
    "encode",
    "generate_token",
    "hash_token",
    "is_valid_plaintext_token",
    "is_valid_stored_hash",
    "token_matches",
]
