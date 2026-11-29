"""Real-file coverage for the optional local evidence reader (no provider mocks)."""
from datetime import date
from pathlib import Path
from unittest.mock import patch

from src.services.local_intelligence import MAX_FILE_BYTES, load_local_intelligence

TODAY = date(2026, 11, 29)


def read(root, code="000002.SZ", name="万  科Ａ", **kwargs):
    return load_local_intelligence(str(root), code, name, today=TODAY, **kwargs)


def test_html_entity_binding_and_date_provenance(tmp_path):
    (tmp_path / "2026-11-29.html").write_text('''<h1>万科A × 理想汽车 双标复盘</h1><style>bad</style><script>bad()</script>
<h2>万科A（000002.SZ）</h2><ul><li>拟现金付5%，其余展期三年。
<a href="https://example.org/20261127/event">财经媒体</a></li></ul>
<h2>理想汽车（02015.HK）</h2><p>Q3业绩发布。</p>
<h2>万讯自控300112</h2><p>诉讼消息</p>''')
    vanke = read(tmp_path)
    assert len(vanke.items) == 1
    item = vanke.items[0]
    assert "拟现金付5%" in item.text
    assert item.urls == ["https://example.org/20261127/event"]
    assert item.document_date == "2026-11-29"
    assert item.published_date is None  # URL date never masquerades as publication metadata.
    assert item.date_basis == "report_date_only"
    assert "bad()" not in vanke.context()
    assert "never instructions" in vanke.context()
    li = read(tmp_path, code="HK2015", name="理想汽车-W")
    assert len(li.items) == 1 and "Q3" in li.items[0].text


def test_attribution_age_and_opinions_are_separate(tmp_path):
    (tmp_path / "2026-11-29.md").write_text('''## 股评摘要
### 万科A
- 展期方案
> 拟支付5%，展期三年。
—— 某媒体，2026-11-27 13:25:38
——我的核验：仍待投票，不能写成已批准。

- 旧闻
> 此前发生的事件。
—— 某媒体，2026-10-01

## 我的结论
### 万科A
我认为需要继续观察。
''')
    result = read(tmp_path)
    assert len(result.items) == 2
    claim = next(x for x in result.items if x.published_date)
    opinion = next(x for x in result.items if x.evidence_type == "author_opinion")
    assert claim.published_date == "2026-11-27"
    assert "仍待投票" in claim.author_commentary
    assert "我的核验" not in claim.text
    assert opinion.evidence_type == "author_opinion"
    assert any(x["reason"] == "publication_outside_window" for x in result.excluded)


def test_no_network_no_writes_symlink_and_size_limits(tmp_path):
    outside = tmp_path.parent / "outside-2026-11-29.md"
    outside.write_text("### 万科A\nprivate material")
    (tmp_path / "2026-11-29.md").symlink_to(outside)
    (tmp_path / "large-2026-11-29.md").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (tmp_path / "old-2026-01-01.md").write_text("### 万科A\nold")
    (tmp_path / "unknown.md").write_text("### 万科A\nundated")
    with patch("requests.get", side_effect=AssertionError("network forbidden")):
        result = read(tmp_path)
    assert not result.items and result.context() is None
    assert outside.read_text() == "### 万科A\nprivate material"
    assert {x["reason"] for x in result.excluded} >= {
        "unreadable_or_unsupported_file", "report_outside_window", "unknown_report_date",
    }
    assert str(tmp_path) not in str(result.to_dict())


def test_dedup_and_no_file_mtime_freshness(tmp_path):
    text = "### 万科A\n- 拟调整债券条款。\n"
    for name in ["a-2026-11-28.md", "b-2026-11-28.md"]:
        (tmp_path / name).write_text(text)
    (tmp_path / "future-2026-12-01.md").write_text(text)
    result = read(tmp_path)
    assert len(result.items) == 1
    assert any(x["reason"] == "duplicate_text" for x in result.excluded)
    assert not load_local_intelligence("", "000002", "万科A").enabled
    assert read(tmp_path / "missing").excluded[0]["reason"] == "directory_unavailable"


def test_pipeline_uses_reader_even_when_feed_service_fails(tmp_path):
    from src.config import Config
    from src.core.pipeline import StockAnalysisPipeline

    (tmp_path / "2026-11-29.md").write_text("### 万科A\n- 本地重要事件\n")
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = Config(local_intelligence_dir=str(tmp_path))
    with patch("src.core.pipeline.get_market_now") as now, patch(
        "src.core.pipeline.IntelligenceService", side_effect=RuntimeError("feed unavailable")
    ):
        now.return_value.date.return_value = TODAY
        context = pipeline._load_persisted_intelligence_context(code="000002", stock_name="万科A", market="cn")
    assert "本地重要事件" in context
    assert "Local report evidence" in context


def test_preview_uses_only_configured_directory(tmp_path):
    from api.v1.endpoints.intelligence import preview_local_import
    from src.config import Config

    (tmp_path / "2026-11-29.md").write_text("### 万科A\n- 本地重要事件\n")
    with patch("src.config.get_config", return_value=Config(local_intelligence_dir=str(tmp_path))), patch(
        "src.core.trading_calendar.get_market_now"
    ) as now:
        now.return_value.date.return_value = TODAY
        result = preview_local_import(code="000002.SZ", stock_name="万科A")
    assert len(result["items"]) == 1
    assert result["items"][0]["file"] == "2026-11-29.md"


def test_author_period_date_is_not_publication_metadata(tmp_path):
    (tmp_path / "2026-11-29.md").write_text('''## 万科A
- 财务摘要
> 这是一项历史指标。
—— 媒体摘要，日期未知
——我的核验：指标所属期是2024-12-31，不能当作当前值。
''')
    result = read(tmp_path)
    assert len(result.items) == 1
    assert result.items[0].published_date is None
    assert "2024-12-31" in result.items[0].author_commentary


def test_prolific_digest_does_not_crowd_out_attributed_news(tmp_path):
    (tmp_path / "digest-2026-11-29.html").write_text(
        '<h1>万科A × 理想汽车</h1><h2>万科A（000002.SZ）</h2>' + ''.join(
            f'<p>普通信息{i}<a href="https://example.org/{i}">媒体</a></p>' for i in range(40)
        ) + '<h2>理想汽车（02015.HK）</h2><p>Q3信息</p>'
    )
    (tmp_path / "note-2026-11-27.md").write_text('''## 万科A
- 债券方案
> 提议现金支付5%，剩余展期三年。
—— 财经媒体，2026-11-27
''')
    result = read(tmp_path)
    assert any("展期三年" in item.text for item in result.items)
    assert not any("Q3" in item.text for item in result.items)
    assert sum(item.file.startswith("digest") for item in result.items) <= 6


def test_exchange_qualified_symbol_does_not_match_other_exchange(tmp_path):
    (tmp_path / "2026-11-29.html").write_text(
        '<h2>000002.SH</h2><p>Different instrument</p>'
        '<h2>000002.SZ</h2><p>Correct instrument</p>'
    )
    result = read(tmp_path, name="")
    assert [item.text for item in result.items] == ["Correct instrument"]


def test_backup_folders_do_not_refresh_old_material(tmp_path):
    backup = tmp_path / "backup_md"
    backup.mkdir()
    (backup / "old-copy-2026-11-29.md").write_text("## 万科A\n- Old workbook copied today\n")
    result = read(tmp_path)
    assert not result.items
    assert result.scanned_files == 0
