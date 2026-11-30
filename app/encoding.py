"""JSON 编解码：保留高精度小数与超浮点范围数值的原始词法。

背景
----
标准库 ``json.loads`` 把所有浮点词法（如 ``0.123...``、``1e400``）转成 Python
``float``：有效位被舍入，超过 float 范围的 ``1e400`` 会被静默钳成 ``inf``，
而 ``json.dumps`` 又拒绝输出 ``inf``（ValueError），导致取页 500；更糟的是
500 发生在响应生成阶段，页号与交付进度此前已推进，客户端重试就跳过了那一行。

做法
----
* 解析：``loads`` 以 ``parse_float=Decimal`` 接收浮点词法，``Decimal`` 直接由
  原始字符构造，不经过 float，精度与指数范围原样保留（整数仍走 int，天然精确）。
* 输出：``dumps`` 用小而显式的递归序列化器，``Decimal`` 直接 ``str()`` 输出为
  JSON 数字词法（如 ``1E+400``），不经过 float，因此既不丢精度也不产生
  Infinity/NaN 这类非标准 JSON 词法。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

# 仅这些标量/容器会出现在本服务的响应与日志行里；显式枚举，拒绝隐式类型转换。


def loads(body: bytes | str) -> Any:
    """解析一行 JSONL；浮点词法保留为 Decimal（原始词法），整数仍为 int。"""
    return json.loads(body, parse_float=Decimal)


def dumps(obj: Any) -> bytes:
    """序列化为 JSON 字节；Decimal 按原始数值词法输出为 JSON 数字。"""
    return "".join(_iter(obj)).encode("utf-8")


def _iter(obj: Any):
    if obj is None:
        yield "null"
    elif obj is True:
        yield "true"
    elif obj is False:
        yield "false"
    elif isinstance(obj, Decimal):
        # Decimal 由原始词法构造，str() 仍是合法 JSON 数字（含 1E+400 这类指数）
        yield str(obj)
    elif isinstance(obj, int):
        yield str(obj)
    elif isinstance(obj, float):
        # 兼容历史数据路径；正常日志行里的浮点已在 loads 阶段转为 Decimal
        yield json.dumps(obj, allow_nan=False)
    elif isinstance(obj, str):
        yield json.dumps(obj, ensure_ascii=False)
    elif isinstance(obj, (list, tuple)):
        yield "["
        for i, item in enumerate(obj):
            if i:
                yield ","
            yield from _iter(item)
        yield "]"
    elif isinstance(obj, dict):
        yield "{"
        for i, (key, value) in enumerate(obj.items()):
            if i:
                yield ","
            yield json.dumps(str(key), ensure_ascii=False)
            yield ":"
            yield from _iter(value)
        yield "}"
    else:  # pragma: no cover - 本服务不会构造其他类型
        raise TypeError(f"object of type {type(obj).__name__!s} is not JSON serializable")
