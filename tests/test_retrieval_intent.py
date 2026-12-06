"""Retrieval intent: subject extraction for 'latest about X', and history triggers."""
import pytest
from brain.core.retrieve import _topic_tsquery, _wants_history, _wants_recency


@pytest.mark.parametrize("q,expected", [
    ("What are my latest emails about Kasparro?", "kasparro"),
    ("any new messages from Ontario Tech", "ontario & tech"),
    ("what are the latest updates", ""),          # no subject: caller falls back to newest of all
])
def test_topic_query_keeps_only_the_subject(q, expected):
    assert _topic_tsquery(q) == expected


def test_topic_query_is_an_and_query_without_operators():
    assert "|" not in _topic_tsquery("latest from a | b ! c") and "!" not in _topic_tsquery("x!y")


@pytest.mark.parametrize("q", [
    "What was the original Kasparro interview slot before it changed?",
    "What was the original price?",
    "Was it rescheduled? what was it before the change",
])
def test_original_and_before_the_change_ask_for_history(q):
    assert _wants_history(q)


def test_plain_questions_are_not_history_or_recency():
    q = "What is my case number for Ontario Tech?"
    assert not _wants_history(q) and not _wants_recency(q)
