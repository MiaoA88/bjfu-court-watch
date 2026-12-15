import json
from types import SimpleNamespace
from unittest.mock import Mock

from src import cli

from src.availability import LIST_PAGE, probe

PAYLOAD = {
    "list": [
        {
            "id": 156,
            "name": "羽毛球综合场馆（收费）",
            "table": {
                "595": [
                    {
                        "abscissa": "1号塑胶场地",
                        "yaxis": "18:00-19:00",
                        "row": {"status": 1, "total": 1, "margin": 1},
                        "date": "2026-11-03",
                    },
                    {
                        "abscissa": "1号塑胶场地",
                        "yaxis": "19:00-20:00",
                        "row": {"status": 5, "total": 1, "margin": 1},
                        "date": "2026-11-03",
                    },
                ]
            },
        }
    ]
}


class StubClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def data(self, method, path, **kwargs):
        self.calls.append({"method": method, "path": path, **kwargs})
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def test_probe_reports_each_day(tmp_path):
    client = StubClient(PAYLOAD)
    results = probe(client, 54, out_dir=tmp_path, days=3, sleep_between=0, page_size=42)

    assert len(results) == 3
    assert all(record["cells"] == 2 for record in results)
    assert all(record["available"] == 1 for record in results), "只有 status=1 的那格算可约"

    first = client.calls[0]
    assert first["path"] == LIST_PAGE
    assert first["params"]["hall_id"] == 54
    assert first["params"]["p"] == 1
    assert first["params"]["page_size"] == 42


def test_probe_saves_only_first_day_payload(tmp_path):
    probe(StubClient(PAYLOAD), 54, out_dir=tmp_path, days=2, sleep_between=0)
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text(encoding="utf-8")) == PAYLOAD


def test_probe_records_errors_without_raising(tmp_path):
    results = probe(StubClient(RuntimeError("接口炸了")), 54, out_dir=tmp_path, days=2, sleep_between=0)
    assert len(results) == 2
    assert all("error" in record for record in results)


def test_anonymous_probe_is_always_anonymous_and_paces_requests(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.yaml"
    config.write_text("venue: {hall_id: 54, page_size: 35}", encoding="utf-8")
    monkeypatch.setenv("EHALL_COOKIE", "dummy")
    monkeypatch.setattr(cli, "build_client", Mock(side_effect=AssertionError("不应构造登录客户端")))
    get = Mock(return_value=SimpleNamespace(status_code=200))
    pause = Mock()
    monkeypatch.setattr("requests.get", get)
    monkeypatch.setattr("src.availability._time_sleep", pause)
    out = tmp_path / "out"
    assert cli.main(["-c", str(config), "probe", "--anonymous", "--days", "3", "--out", str(out)]) == 0
    assert get.call_count == 3 and pause.call_count == 2
    for call in get.call_args_list:
        assert call.kwargs["params"]["page_size"] == 35
        assert "headers" not in call.kwargs and "cookies" not in call.kwargs
    text = capsys.readouterr().out
    assert text.count("HTTP 200") == 3 and "可约" not in text
    assert not out.exists()
