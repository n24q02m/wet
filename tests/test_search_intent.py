"""Intent classifier, multi-step query planner, plan merge and site boost.

All pure functions: no network, no LLM, deterministic. ``now`` is pinned so
the date cues do not depend on the wall clock.
"""

from __future__ import annotations

import json
import unicodedata
from datetime import UTC, datetime

import pytest

from wet.cache import INTENT_TTLS, ttl_for_intent
from wet.sources.search_strategies import (
    CONFIDENCE_THRESHOLD,
    INTENTS,
    MAX_PLAN_STEPS,
    SCHOLARLY_DOMAINS,
    SEARCH_STRATEGIES,
    IntentResult,
    PlanStep,
    apply_site_boost,
    classify_intent,
    is_scholarly_site,
    merge_plan_results,
    plan_queries,
)
from wet.sources.vietnamese import is_vietnamese_site

NOW = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)


def _classify(query: str) -> IntentResult:
    return classify_intent(query, now=NOW)


def _queries(steps: list[PlanStep]) -> list[str]:
    return [step.query for step in steps]


# ---------------------------------------------------------------------------
# classify_intent
# ---------------------------------------------------------------------------


class TestClassifyIntent:
    @pytest.mark.parametrize(
        ("query", "intent"),
        [
            ("what is a vector database", "lookup"),
            ("define idempotent", "lookup"),
            ("kubernetes là gì", "lookup"),
            ("định nghĩa điện toán đám mây", "lookup"),
            ("how to install docker on ubuntu", "howto"),
            ("python asyncio tutorial", "howto"),
            ("hướng dẫn cài đặt docker", "howto"),
            ("huong dan cai dat docker", "howto"),
            ("cách thay đổi mật khẩu gmail", "howto"),
            ("react vs vue", "comparison"),
            ("postgres versus mysql", "comparison"),
            ("difference between tcp and udp", "comparison"),
            ("so sánh react và vue", "comparison"),
            ("react và vue khác nhau như thế nào", "comparison"),
            ("react hay vue tốt hơn", "comparison"),
            ("latest ai news", "news"),
            ("breaking news earthquake", "news"),
            ("tin tức công nghệ hôm nay", "news"),
            ("giá vàng mới nhất hôm nay", "news"),
            ("transformer attention paper arxiv", "academic"),
            ("peer-reviewed study on intermittent fasting", "academic"),
            ("nghiên cứu về học sâu", "academic"),
            ("10.1145/3292500.3330701", "academic"),
        ],
    )
    def test_intent_per_query(self, query, intent):
        result = _classify(query)

        assert result.intent == intent
        assert result.confident
        assert result.signals

    def test_no_cue_defaults_to_lookup_with_zero_confidence(self):
        result = _classify("rust borrow checker")

        assert result.intent == "lookup"
        assert result.confidence == 0.0
        assert result.fallback == "lookup"
        assert result.signals == ()
        assert not result.confident

    def test_empty_query(self):
        result = _classify("")

        assert result.intent == "lookup"
        assert result.confidence == 0.0
        assert not result.vietnamese

    def test_confidence_is_bounded_and_grows_with_agreeing_cues(self):
        one = _classify("python tutorial")
        two = _classify("step by step python tutorial")

        assert 0.0 < one.confidence < two.confidence <= 1.0

    def test_competing_cues_lower_confidence_and_set_the_fallback(self):
        result = _classify("how to install the latest node")

        assert result.intent == "howto"
        assert result.fallback == "news"
        assert result.confidence < _classify("how to install node").confidence

    def test_tie_breaks_on_intent_priority(self):
        # one strong comparison cue against one strong howto cue
        result = _classify("tutorial react vs vue")

        assert result.scores["comparison"] == result.scores["howto"]
        assert result.intent == "comparison"
        assert result.fallback == "howto"

    def test_recent_year_is_a_weak_news_cue(self):
        result = _classify("python release 2026")

        assert result.intent == "news"
        assert not result.confident
        assert result.confidence < CONFIDENCE_THRESHOLD

    def test_distant_year_is_not_a_news_cue(self):
        assert _classify("the 1998 asian financial crisis").intent == "lookup"

    def test_explicit_date_is_a_news_cue(self):
        result = _classify("cloudflare outage 2026-11-26")

        assert result.intent == "news"
        assert result.confident

    def test_vietnamese_day_month_date_is_a_news_cue(self):
        assert _classify("giá xăng ngày 27/11").intent == "news"

    def test_default_now_uses_the_wall_clock(self):
        this_year = datetime.now(UTC).year

        assert classify_intent(f"election results {this_year}").intent == "news"

    def test_vietnamese_flag(self):
        assert _classify("hướng dẫn cài đặt docker").vietnamese
        assert _classify("huong dan cai dat docker").vietnamese
        assert not _classify("how to install docker").vietnamese

    def test_accented_unaccented_and_decomposed_agree(self):
        accented = _classify("so sánh react và vue")
        unaccented = _classify("so sanh react va vue")
        decomposed = _classify(unicodedata.normalize("NFD", "so sánh react và vue"))

        assert accented.intent == unaccented.intent == decomposed.intent
        assert accented.scores == decomposed.scores

    def test_folded_vietnamese_cues_do_not_leak_into_english_words(self):
        # "đổi" folds to "doi"; that must not count as the DOI academic cue
        assert _classify("thay đổi mật khẩu").intent != "academic"
        assert "academic" not in _classify("thay đổi mật khẩu").scores

    @pytest.mark.parametrize(
        "query",
        ["ket qua doi tuyen viet nam hom nay", "thay doi mat khau gmail"],
    )
    def test_unaccented_vietnamese_doi_is_not_the_doi_cue(self, query):
        # "doi" (đội, đổi) typed without diacritics is a common Vietnamese word
        result = _classify(query)

        assert "academic" not in result.scores
        assert ttl_for_intent(*result.ttl_intents()) < INTENT_TTLS["academic"]

    @pytest.mark.parametrize(
        ("query", "signal"),
        [
            ("doi: 10.1145/3292500.3330701", "doi:"),
            ("resolve doi.org links in a bibliography", "doi.org"),
            ("https://doi.org/10.1038/nature14539", "doi.org"),
        ],
    )
    def test_explicit_doi_forms_are_academic(self, query, signal):
        result = _classify(query)

        assert result.intent == "academic"
        assert result.confident
        assert signal in result.signals

    @pytest.mark.parametrize(
        "query",
        [
            "market research report",
            "user research case study",
            "how to use google docs",
            "tài liệu ôn thi đại học",
        ],
    )
    def test_everyday_words_do_not_earn_the_week_long_ttl(self, query):
        result = _classify(query)

        assert ttl_for_intent(*result.ttl_intents()) < INTENT_TTLS["academic"]

    def test_one_medium_cue_alone_is_not_confident(self):
        result = _classify("giá vàng mới nhất")

        assert result.intent == "news"
        assert result.confidence == 0.5
        assert not result.confident
        assert result.ttl_intents() == ("news", "lookup")

    def test_strong_cue_against_a_competing_medium_cue_is_not_confident(self):
        result = _classify("how to compare two strings in python")

        assert result.intent == "howto"
        assert result.fallback == "comparison"
        assert not result.confident

    @pytest.mark.parametrize(
        "query", ["debug python in vs code", "install vs code on ubuntu"]
    )
    def test_vs_code_is_the_editor_not_a_comparison(self, query):
        assert "comparison" not in _classify(query).scores

    @pytest.mark.parametrize(
        "query", ["react vs. vue", "vs code vs intellij", "intellij vs vs code"]
    )
    def test_versus_between_two_items_is_a_comparison(self, query):
        result = _classify(query)

        assert result.intent == "comparison"
        assert result.signals == ("vs",)

    @pytest.mark.parametrize("query", ["vs", "react vs", "vs react"])
    def test_versus_without_an_item_on_each_side_is_not_a_cue(self, query):
        assert "comparison" not in _classify(query).scores

    def test_documentation_cue_marks_reference_docs(self):
        assert _classify("fastapi middleware documentation").reference_docs
        assert _classify("fastapi api reference").reference_docs
        assert _classify("tài liệu api fastapi").reference_docs
        assert _classify("tài liệu tham khảo fastapi").reference_docs
        assert not _classify("fastapi middleware").reference_docs
        # "docs" and "tài liệu" alone also name products and study material
        assert not _classify("how to use google docs").reference_docs
        assert not _classify("tài liệu ôn thi đại học").reference_docs

    def test_ttl_intents_follow_confidence(self):
        assert _classify("latest ai news").ttl_intents() == ("news",)
        # low confidence: bound the TTL by the fallback too
        assert _classify("python release 2026").ttl_intents() == ("news", "lookup")
        # documentation queries cache like docs
        assert _classify("what is the fastapi documentation").ttl_intents() == ("docs",)
        assert _classify("rust borrow checker").ttl_intents() == ("lookup",)

    def test_to_dict_is_json_ready(self):
        block = _classify("hướng dẫn cài đặt docker").to_dict()

        assert block["type"] == "howto"
        assert block["fallback"] == "lookup"
        assert block["locale"] == "vi-VN"
        assert isinstance(block["confidence"], float)
        assert block["signals"] == ["hướng dẫn", "cài đặt"]
        json.dumps(block)

    def test_to_dict_locale_is_none_for_other_languages(self):
        assert _classify("python tutorial").to_dict()["locale"] is None

    def test_public_constants(self):
        assert INTENTS == ("lookup", "howto", "comparison", "news", "academic")
        assert SEARCH_STRATEGIES == ("auto", "plan", "single")
        assert 0.0 < CONFIDENCE_THRESHOLD < 1.0
        assert MAX_PLAN_STEPS == 4


# ---------------------------------------------------------------------------
# plan_queries
# ---------------------------------------------------------------------------


class TestPlanQueries:
    def _plan(self, query: str, **kwargs) -> list[PlanStep]:
        return plan_queries(query, _classify(query), **kwargs)

    def test_lookup_is_a_single_unchanged_step(self):
        steps = self._plan("what is a vector database")

        assert len(steps) == 1
        step = steps[0]
        assert step.query == "what is a vector database"
        assert step.purpose == "original"
        assert step.time_range is None
        assert step.categories == "general"
        assert step.include_domains is None
        assert step.language is None

    def test_howto_keeps_the_query(self):
        assert _queries(self._plan("how to install docker")) == [
            "how to install docker"
        ]

    def test_comparison_expands_into_items(self):
        steps = self._plan("react vs vue")

        assert _queries(steps) == ["react vs vue", "react", "vue"]
        assert [s.purpose for s in steps] == ["original", "item", "item"]

    def test_comparison_adds_a_vs_query(self):
        steps = self._plan("difference between tcp and udp")

        assert _queries(steps) == [
            "difference between tcp and udp",
            "tcp vs udp",
            "tcp",
            "udp",
        ]
        assert [s.purpose for s in steps] == ["original", "versus", "item", "item"]

    def test_vietnamese_comparison(self):
        steps = self._plan("so sánh react và vue")

        assert _queries(steps) == [
            "so sánh react và vue",
            "react vs vue",
            "react",
            "vue",
        ]
        assert all(step.language == "vi" for step in steps)

    def test_vietnamese_comparison_with_trailing_cue(self):
        steps = self._plan("react hay vue tốt hơn")

        assert _queries(steps)[1:] == ["react vs vue", "react", "vue"]

    def test_comparison_shared_context_goes_on_every_item(self):
        steps = self._plan("react vs vue for large apps")

        assert _queries(steps) == [
            "react vs vue for large apps",
            "react for large apps",
            "vue for large apps",
        ]

    def test_vs_code_is_one_item(self):
        assert _queries(self._plan("vs code vs intellij")) == [
            "vs code vs intellij",
            "vs code",
            "intellij",
        ]
        # "with vs code" is not "with" versus "code"
        steps = self._plan("compare jetbrains with vs code which is better")
        assert _queries(steps) == ["compare jetbrains with vs code which is better"]

    def test_comparison_without_separable_items_stays_single(self):
        assert _queries(self._plan("compare frameworks")) == ["compare frameworks"]

    def test_plain_and_is_not_split_without_a_comparison_cue(self):
        # "and" only separates items after an explicit comparison cue
        assert _queries(self._plan("pros and cons of remote work")) == [
            "pros and cons of remote work"
        ]

    def test_plan_is_capped(self):
        steps = self._plan("react vs vue vs svelte vs solid vs angular")

        assert len(steps) == MAX_PLAN_STEPS
        assert _queries(steps) == [
            "react vs vue vs svelte vs solid vs angular",
            "react",
            "vue",
            "svelte",
        ]

    def test_news_adds_a_recency_filter(self):
        steps = self._plan("latest ai news")

        assert len(steps) == 1
        assert steps[0].time_range == "week"

    @pytest.mark.parametrize(
        ("query", "time_range"),
        [
            ("ai news today", "day"),
            ("tin tức công nghệ hôm nay", "day"),
            ("tech news this month", "month"),
            ("tin tức tháng này", "month"),
            ("tin tức năm nay", "year"),
        ],
    )
    def test_news_recency_follows_the_date_cue(self, query, time_range):
        assert self._plan(query)[0].time_range == time_range

    def test_caller_time_range_wins(self):
        steps = self._plan("latest ai news", time_range="month")

        assert steps[0].time_range == "month"

    def test_vietnamese_news_adds_a_no_diacritics_variant(self):
        steps = self._plan("tin tức công nghệ hôm nay")

        assert _queries(steps) == [
            "tin tức công nghệ hôm nay",
            "tin tuc cong nghe hom nay",
        ]
        assert steps[1].purpose == "no_diacritics"
        assert steps[1].time_range == "day"
        assert steps[1].language == "vi"

    def test_academic_adds_science_category_and_scholarly_sources(self):
        steps = self._plan("transformer attention research paper")

        assert steps[0].categories == "science"
        assert steps[0].include_domains is None
        assert steps[1].purpose == "scholarly"
        assert steps[1].query == "transformer attention research paper"
        assert steps[1].include_domains == SCHOLARLY_DOMAINS
        assert len(steps) == 2

    def test_academic_respects_caller_filters(self):
        steps = self._plan(
            "transformer attention research paper",
            categories="it",
            include_domains=["example.org"],
        )

        assert len(steps) == 1
        assert steps[0].categories == "it"
        assert steps[0].include_domains == ("example.org",)

    def test_low_confidence_plans_like_lookup(self):
        assert _queries(self._plan("python release 2026")) == ["python release 2026"]
        assert self._plan("python release 2026")[0].time_range is None

    def test_unaccented_vietnamese_gets_a_restored_variant(self):
        steps = self._plan("huong dan cai dat docker")

        assert _queries(steps) == [
            "huong dan cai dat docker",
            "hướng dẫn cài đặt docker",
        ]
        assert steps[1].purpose == "diacritics"

    def test_compound_variant(self):
        steps = self._plan("du lịch việt nam")

        assert _queries(steps) == [
            "du lịch việt nam",
            "du lich viet nam",
            "du lịch vietnam",
        ]
        assert steps[2].purpose == "compound"

    def test_caller_language_is_kept(self):
        steps = self._plan("so sánh react và vue", language="en")

        assert {step.language for step in steps} == {"en"}

    def test_step_to_dict(self):
        step = self._plan("transformer attention research paper")[1]

        assert step.to_dict() == {
            "query": "transformer attention research paper",
            "purpose": "scholarly",
            "time_range": None,
            "categories": "general",
            "include_domains": list(SCHOLARLY_DOMAINS),
            "language": None,
        }


# ---------------------------------------------------------------------------
# merge_plan_results
# ---------------------------------------------------------------------------


def _envelope(*urls: str, **extra) -> str:
    return json.dumps(
        {
            "results": [{"url": u, "title": u, "content": f"body {u}"} for u in urls],
            "total": len(urls),
            **extra,
        }
    )


def _step(query: str, purpose: str = "original") -> PlanStep:
    return PlanStep(query=query, purpose=purpose)


class TestMergePlanResults:
    def test_interleaves_dedupes_and_tags(self):
        raw = merge_plan_results(
            [
                (
                    _step("react vs vue"),
                    _envelope(
                        "https://a.com",
                        "https://b.com/",
                        "https://c.com",
                        search_backend={"selected": "tavily"},
                    ),
                ),
                (_step("react", "item"), _envelope("https://b.com", "https://d.com")),
            ]
        )
        data = json.loads(raw)

        # round-robin by rank: a (step 1), b (step 2), b/ is a duplicate,
        # d (step 2), c (step 1)
        assert [r["url"] for r in data["results"]] == [
            "https://a.com",
            "https://b.com",
            "https://d.com",
            "https://c.com",
        ]
        assert [r["plan_step"] for r in data["results"]] == [
            "original",
            "item",
            "item",
            "original",
        ]
        assert data["total"] == 4
        assert data["search_backend"] == {"selected": "tavily"}
        assert data["plan"] == [
            {**_step("react vs vue").to_dict(), "results": 3, "error": None},
            {**_step("react", "item").to_dict(), "results": 2, "error": None},
        ]

    def test_failed_steps_are_reported_not_fatal(self):
        raw = merge_plan_results(
            [
                (_step("a"), "Error: backend down"),
                (_step("b", "item"), "not json"),
                (
                    _step("c", "item"),
                    json.dumps({"results": [], "error": "Search backends exhausted"}),
                ),
                (_step("d", "item"), _envelope("https://ok.com")),
            ]
        )
        data = json.loads(raw)

        assert [r["url"] for r in data["results"]] == ["https://ok.com"]
        errors = [entry["error"] for entry in data["plan"]]
        assert errors[0] == "Error: backend down"
        assert errors[1] == "unparseable backend payload"
        assert errors[2] == "Search backends exhausted"
        assert errors[3] is None
        assert "error" not in data

    def test_every_step_failing_returns_the_first_payload(self):
        assert (
            merge_plan_results(
                [(_step("a"), "Error: first"), (_step("b", "item"), "Error: second")]
            )
            == "Error: first"
        )

    def test_results_without_url_are_kept_once(self):
        raw = merge_plan_results(
            [
                (_step("a"), json.dumps({"results": [{"title": "t", "content": "x"}]})),
                (
                    _step("b", "item"),
                    json.dumps({"results": [{"title": "t", "content": "x"}]}),
                ),
            ]
        )

        assert len(json.loads(raw)["results"]) == 1

    def test_non_dict_results_are_skipped(self):
        raw = merge_plan_results(
            [(_step("a"), json.dumps({"results": ["junk", {"url": "https://a.com"}]}))]
        )

        assert [r["url"] for r in json.loads(raw)["results"]] == ["https://a.com"]

    def test_envelope_that_is_not_an_object_counts_as_failed(self):
        raw = merge_plan_results(
            [(_step("a"), json.dumps([1, 2])), (_step("b"), _envelope("https://b.com"))]
        )

        data = json.loads(raw)
        assert data["plan"][0]["error"] == "unparseable backend payload"
        assert [r["url"] for r in data["results"]] == ["https://b.com"]

    def test_results_that_are_not_a_list_count_as_empty(self):
        raw = merge_plan_results(
            [
                (_step("a"), json.dumps({"results": {"url": "https://a.com"}})),
                (_step("b", "item"), _envelope("https://b.com")),
            ]
        )

        data = json.loads(raw)
        assert data["plan"][0] == {**_step("a").to_dict(), "results": 0, "error": None}
        assert [r["url"] for r in data["results"]] == ["https://b.com"]


# ---------------------------------------------------------------------------
# apply_site_boost
# ---------------------------------------------------------------------------


class TestApplySiteBoost:
    def test_boost_lifts_a_close_matching_result_without_touching_score(self):
        results = [
            {"url": "https://a.com", "source_domain": "a.com", "score": 0.90},
            {"url": "https://vnexpress.net/x", "score": 0.85},
            {"url": "https://b.com", "score": 0.40},
            {"url": "https://tuoitre.vn/y", "score": 0.10},
        ]

        boosted = apply_site_boost(results, is_vietnamese_site, reason="vi-VN")

        assert [r["url"] for r in boosted] == [
            "https://vnexpress.net/x",
            "https://a.com",
            "https://b.com",
            "https://tuoitre.vn/y",
        ]
        assert boosted[0]["score"] == 0.85
        assert boosted[0]["site_boost"] == {"reason": "vi-VN", "value": 0.1}
        assert "site_boost" not in boosted[1]
        # inputs are not mutated
        assert "site_boost" not in results[1]

    def test_rank_prior_when_scores_are_missing(self):
        results = [{"url": f"https://r{i}.com"} for i in range(6)]
        results.append({"url": "https://vi.wikipedia.org/wiki/X"})

        boosted = apply_site_boost(results, is_vietnamese_site, reason="vi-VN")

        # 1/7 + 0.1 outranks 1/5 and 1/6 but not 1/4
        assert [r["url"] for r in boosted][3:5] == [
            "https://r3.com",
            "https://vi.wikipedia.org/wiki/X",
        ]

    def test_no_match_keeps_order(self):
        results = [{"url": "https://a.com", "score": 0.1}, {"url": "https://b.com"}]

        boosted = apply_site_boost(results, is_vietnamese_site, reason="vi-VN")

        assert [r["url"] for r in boosted] == ["https://a.com", "https://b.com"]
        assert all("site_boost" not in r for r in boosted)

    def test_empty(self):
        assert apply_site_boost([], is_vietnamese_site, reason="vi-VN") == []

    def test_malformed_url_is_never_boosted(self):
        seen: list[str] = []
        results = [{"url": "http://[::1"}, {"url": "https://tuoitre.vn/x"}]

        boosted = apply_site_boost(
            results, lambda host: seen.append(host) or host != "", reason="any"
        )

        assert seen == ["", "tuoitre.vn"]
        assert "site_boost" not in boosted[0]
        assert boosted[1]["site_boost"] == {"reason": "any", "value": 0.1}

    def test_scholarly_sites(self):
        assert is_scholarly_site("arxiv.org")
        assert is_scholarly_site("www.semanticscholar.org")
        assert is_scholarly_site("pubmed.ncbi.nlm.nih.gov")
        assert not is_scholarly_site("example.com")
        assert not is_scholarly_site("")
