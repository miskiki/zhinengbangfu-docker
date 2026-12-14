"""进程内 LLM 结果缓存（LRU + TTL）。

中文说明：
推荐链路里反复执行的两类模型调用——对症判断、条款核验——在同一家庭、同一批候选政策下
结果高度稳定。把它们的结果按“输入指纹”缓存起来，可以在用户重复研判、补充后重算、
批量重试等场景直接复用，显著降低时延与模型负载。

设计约束：
1）只缓存**完整输入内容**的哈希（提示词+候选），输入变化必然换 key，不会串结果；
2）LRU 限容 + TTL 过期，防止长驻进程内存膨胀或长期使用陈旧结论；
3）单进程内存缓存，不引入外部依赖；多进程部署时各进程独立缓存，属于可接受的加速层。
"""

from __future__ import annotations

from collections import OrderedDict
from time import monotonic
from typing import Any, Optional


class TTLCache:
    """带过期时间的有界 LRU 缓存。

    用法：get 未命中返回 None；put 超容时淘汰最久未使用项。
    """

    def __init__(self, max_entries: int, ttl_sec: float) -> None:
        """初始化有界 TTL 缓存，设置最大容量与过期秒数。"""
        self._data: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()
        self._max = max(1, int(max_entries))
        self._ttl = float(ttl_sec)

    def get(self, key: str) -> Optional[Any]:
        """读取缓存值；不存在或已过期返回 None。"""
        hit = self._data.get(key)
        if hit is None:
            return None
        ts, value = hit
        if monotonic() - ts > self._ttl:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def put(self, key: str, value: Any) -> None:
        """写入缓存并执行 LRU 淘汰。"""
        self._data[key] = (monotonic(), value)
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def clear(self) -> None:
        """清空缓存（配置/提示词变更后可由调用方主动触发）。"""
        self._data.clear()
