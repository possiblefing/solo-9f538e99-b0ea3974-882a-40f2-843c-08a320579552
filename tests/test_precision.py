"""数值保真与原子交付回归。

覆盖两类历史缺陷：
* 高精度小数被 float 舍入、1e400 这类超 float 范围的合法数值导致取页 500；
* 500 发生在响应生成阶段，页号/交付进度已推进，重试直接跳到下一行。
"""
import gzip
import io
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app import encoding

client = TestClient(app)


def gz_from_bytes(raw_lines: list[bytes]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        for ln in raw_lines:
            gz.write(ln + b"\n")
    return buf.getvalue()


def upload_raw(raw_lines: list[bytes], **cfg) -> str:
    data = {
        "level": str(cfg.get("level", "ERROR")),
        "min_duration_ms": str(cfg.get("min_duration_ms", 1000)),
        "page_size": str(cfg.get("page_size", 50)),
        "max_pending_bytes": str(cfg.get("max_pending_bytes", 1_000_000)),
    }
    r = client.post(
        "/sessions",
        files={"file": ("deploy.jsonl.gz", gz_from_bytes(raw_lines), "application/gzip")},
        data=data,
    )
    assert r.status_code == 201, r.text
    return r.json()["session_id"]


# ---------------------------------------------------------------------------
# 高精度小数 / 超范围数值：取页与重取都按原词法作为 JSON 数字返回
# ---------------------------------------------------------------------------
PRECISION_LINES = [
    # 行1：超 float 范围的合法数值（1e400）+ 38 位有效位小数 + 大整数
    b'{"level":"ERROR","msg":"big","duration_ms":1e400,'
    b'"ratio":0.123456789012345678901234567890123456789,"count":123456789012345678901234567890}',
    # 行2：极小指数值，float 会被舍成 0
    b'{"level":"ERROR","msg":"tiny","duration_ms":1e-400}',
    # 行3：负向超范围 + 指数写法的慢请求
    b'{"level":"INFO","msg":"slow","duration_ms":1.5e400}',
]


def test_extreme_numbers_round_trip_with_original_lexeme():
    sid = upload_raw(PRECISION_LINES, page_size=10)

    r = client.post(f"/sessions/{sid}/streams/errors/pages/next")
    assert r.status_code == 200, r.text
    page_no = r.json()["page_no"]

    # 响应体本身是严格 JSON（标准库解析器，不接受 Infinity/NaN）且保留原词法
    strict = json.loads(r.content, parse_constant=lambda c: pytest.fail(f"non-standard token {c}"))
    rows = strict["rows"]
    assert [row["line_no"] for row in rows] == [1, 2]
    # 原始数值作为 JSON 数字逐值保留（Decimal 规范化指数写法 1E+400，数值即 1e400）
    assert b"1E+400" in r.content
    assert b"0.123456789012345678901234567890123456789" in r.content
    assert b"123456789012345678901234567890" in r.content
    assert b"1E-400" in r.content
    assert b"Infinity" not in r.content and b"NaN" not in r.content

    # 解析回 Decimal 后数值与原词法一致；大整数保持 int 精度
    parsed = json.loads(r.content, parse_float=__import__("decimal").Decimal)
    b1 = parsed["rows"][0]["body"]
    assert str(b1["ratio"]) == "0.123456789012345678901234567890123456789"
    assert str(b1["duration_ms"]) == "1E+400"
    assert b1["count"] == 123456789012345678901234567890
    assert isinstance(b1["count"], int)
    assert str(parsed["rows"][1]["body"]["duration_ms"]) == "1E-400"

    # 1e400 与 1.5e400 都 >= 1000：slow 路同样命中且保真
    r = client.post(f"/sessions/{sid}/streams/slow/pages/next")
    assert r.status_code == 200, r.text
    assert [row["line_no"] for row in r.json()["rows"]] == [1, 3]
    assert b"1.5E+400" in r.content

    # 未确认页按原页号重取：行号一致、数值词法与首次交付完全一致
    again = client.get(f"/sessions/{sid}/streams/errors/pages/{page_no}")
    assert again.status_code == 200
    assert again.json()["refetch"] is True
    assert [row["line_no"] for row in again.json()["rows"]] == [1, 2]
    assert b"1E+400" in again.content
    assert b"1E-400" in again.content
    assert b"0.123456789012345678901234567890123456789" in again.content
    assert b"Infinity" not in again.content

    # 重取后仍可确认；确认后续扫/状态正常
    ack = client.post(f"/sessions/{sid}/streams/errors/pages/{page_no}/ack")
    assert ack.status_code == 200
    client.delete(f"/sessions/{sid}")


def test_encoding_unit_preserves_lexemes():
    # 关键往返：Decimal 由原词法构造，输出仍是合法 JSON 数字，不经过 float
    assert encoding.dumps(encoding.loads("1e400")) == b"1E+400"
    assert encoding.dumps(encoding.loads("-1e400")) == b"-1E+400"
    assert encoding.dumps(encoding.loads("0.123456789012345678901234567890123456789")) == (
        b"0.123456789012345678901234567890123456789"
    )
    assert encoding.dumps(encoding.loads("1e-400")) == b"1E-400"
    # 普通结构仍为合法严格 JSON
    out = encoding.dumps({"a": [1, True, None, "x"]})
    assert json.loads(out) == {"a": [1, True, None, "x"]}


# ---------------------------------------------------------------------------
# 响应生成失败：页号/进度不推进，已暂存行留给重试，不跳行
# ---------------------------------------------------------------------------
def test_render_failure_leaves_page_retryable(monkeypatch):
    sid = upload_raw(
        [
            b'{"level":"ERROR","msg":"a","duration_ms":1e400}',  # 行1
            b'{"level":"ERROR","msg":"b","duration_ms":1}',      # 行2
        ],
        page_size=1,
    )
    real_dumps = encoding.dumps
    calls = {"n": 0}

    def flaky_dumps(obj):
        # 只让第一次取页的响应生成失败；状态接口等小响应不受影响
        if isinstance(obj, dict) and "rows" in obj and calls["n"] == 0:
            calls["n"] += 1
            raise RuntimeError("simulated response generation failure")
        return real_dumps(obj)

    monkeypatch.setattr("app.session.encoding.dumps", flaky_dumps)
    failing_client = TestClient(app, raise_server_exceptions=False)

    # 第一次取页：响应生成失败 → 500
    r = failing_client.post(f"/sessions/{sid}/streams/errors/pages/next")
    assert r.status_code == 500

    monkeypatch.undo()

    # 进度未推进：没有已登记页、delivered=0；行 1 已扫描暂存（page_size=1，凑够即停）
    st = client.get(f"/sessions/{sid}").json()
    assert st["streams"]["errors"]["delivered"] == 0
    assert st["streams"]["errors"]["unconfirmed_pages"] == []
    assert st["lines_scanned"] == 1

    # 重试：仍从行 1 开始、页号仍是 1，没有跳到行 2
    r = client.post(f"/sessions/{sid}/streams/errors/pages/next")
    assert r.status_code == 200
    assert r.json()["page_no"] == 1
    assert [row["line_no"] for row in r.json()["rows"]] == [1]
    assert b"1E+400" in r.content

    # 未确认的页 1 可按原页号重取与确认
    again = client.get(f"/sessions/{sid}/streams/errors/pages/1")
    assert again.status_code == 200
    assert [row["line_no"] for row in again.json()["rows"]] == [1]
    assert client.post(f"/sessions/{sid}/streams/errors/pages/1/ack").status_code == 200

    # 再取才是行 2、页号 2
    r = client.post(f"/sessions/{sid}/streams/errors/pages/next")
    assert r.json()["page_no"] == 2
    assert [row["line_no"] for row in r.json()["rows"]] == [2]
    client.delete(f"/sessions/{sid}")


def test_render_failure_during_pause_keeps_lookahead(monkeypatch):
    """暂停场景下渲染失败：lookahead 不丢，扫描沿原解压进度继续（不重复解压）。"""
    lines = [b'{"level":"ERROR","msg":"a","duration_ms":1e400}']
    sid = upload_raw(lines, page_size=10)
    real_dumps = encoding.dumps

    def flaky_dumps(obj):
        if isinstance(obj, dict) and obj.get("rows"):
            raise RuntimeError("boom")
        return real_dumps(obj)

    monkeypatch.setattr("app.session.encoding.dumps", flaky_dumps)
    failing_client = TestClient(app, raise_server_exceptions=False)
    assert failing_client.post(f"/sessions/{sid}/streams/errors/pages/next").status_code == 500
    monkeypatch.undo()

    st = client.get(f"/sessions/{sid}").json()
    assert st["streams"]["errors"]["delivered"] == 0
    # 重试成功，行号与解压进度不变
    r = client.post(f"/sessions/{sid}/streams/errors/pages/next")
    assert r.status_code == 200
    assert [row["line_no"] for row in r.json()["rows"]] == [1]
    assert client.get(f"/sessions/{sid}").json()["lines_scanned"] == 1
    client.delete(f"/sessions/{sid}")
