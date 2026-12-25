"""Multi-turn benchmark datasets (Stage 3.8.6, dsh-multiturn-evaluation): schema, rules, versions."""

import copy
import json
import uuid

import pytest

from app.modules.evaluation import decisions as dc
from app.modules.evaluation import multiturn as mt
from app.modules.evaluation.dataset import DatasetError, load_dataset

DOC_A = "11111111-1111-4111-8111-111111111111"
DOC_B = "22222222-2222-4222-8222-222222222222"
C1, C2, C3 = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
NOW = "2026-12-25T10:00:00+00:00"


def ev(chunk=C1, doc=DOC_A, grade=3, quotes=("a quote",)):
    return {"chunk_id": chunk, "document_id": doc, "grade": grade, "quotes": list(quotes)}


def turn(
    n,
    msg,
    *,
    behavior="answer",
    answerability="answerable",
    context=False,
    retrieval="retrieve",
    query="",
    answer="An answer.",
    evidence=None,
    **extra,
):
    evidence = [ev()] if evidence is None else evidence
    t = {
        "turn_id": n,
        "user_message": msg,
        "expected_behavior": behavior,
        "expected_answer": answer,
        "answerability": answerability,
        "context_required": context,
        "expected_retrieval_behavior": retrieval,
        "standalone_query": (query or msg) if retrieval in ("retrieve", "rewrite_and_retrieve") else None,
        "evidence": evidence,
        "evidence_chunk_ids": list(dict.fromkeys(e["chunk_id"] for e in evidence)),
    }
    t.update(extra)
    return t


def conversation(
    cid="MT-ER-001", category="entity_resolution", turns=None, deps=None, entities=None, **extra
):
    turns = turns or [
        turn(1, "Which episode covers self-compassion?"),
        turn(
            2,
            "Who hosts that episode?",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Who hosts the self-compassion episode?",
            evidence=[ev(C2)],
        ),
        turn(3, "Summarise it in one line.", context=True, retrieval="reuse_context", evidence=[ev(C1)]),
    ]
    deps = (
        deps
        if deps is not None
        else [
            {"turn_id": 2, "depends_on": [1], "kind": "entity", "description": "the episode from turn 1"},
            {"turn_id": 3, "depends_on": [1, 2], "kind": "prior_answer", "description": "the answers so far"},
        ]
    )
    entities = (
        entities
        if entities is not None
        else [
            {
                "turn_id": 2,
                "mention": "that episode",
                "refers_to": "the self-compassion episode",
                "introduced_in_turn": 1,
            }
        ]
    )
    chunks, docs = mt.derived_ids(turns)
    c = {
        "conversation_id": cid,
        "category": category,
        "difficulty": "medium",
        "description": "Tests references.",
        "initial_context": None,
        "turns": turns,
        "expected_behavior": "Tracks the episode.",
        "expected_answer": "The episode and its host.",
        "evidence_chunk_ids": chunks,
        "expected_document_ids": docs,
        "context_dependencies": deps,
        "entity_references": entities,
        "evaluation_criteria": ["resolves the episode"],
        "review_status": "draft",
        "validation_status": "pending",
    }
    c.update(extra)
    return c


def dataset(conversations=None, **extra):
    d = {
        "schema_version": "1",
        "dataset_name": mt.DATASET_NAME,
        "dataset_version": "0.1-draft",
        "language": "en",
        "synthetic": False,
        "description": "test",
        "created_at": NOW,
        "validated_by": None,
        "validated_at": None,
        "sources": [
            {"document_id": DOC_A, "version_id": str(uuid.UUID(int=10)), "slug": "a"},
            {"document_id": DOC_B, "version_id": str(uuid.UUID(int=11)), "slug": "b"},
        ],
        "conversations": conversations if conversations is not None else [conversation()],
        "history": [{"dataset_version": "0.1-draft", "date": "2026-12-25", "summary": "first draft"}],
    }
    d.update(extra)
    return d


def problems(data) -> list[str]:
    try:
        mt.parse_multiturn_draft(data)
    except DatasetError as exc:
        return [str(i) for i in exc.issues]
    return []


def has(data, fragment: str) -> bool:
    found = problems(data)
    return any(fragment in p for p in found), found


# ---------------------------------------------------------------------------------------------- schema


def test_valid_draft_parses_with_checksum_and_summary():
    loaded = mt.parse_multiturn_draft(dataset())
    assert len(loaded.checksum) == 64 and loaded.ids() == ["MT-ER-001"]
    s = mt.multiturn_summary(loaded.dataset)
    assert s["conversations"] == 1 and s["turns"] == 3 and s["context_required_turns"] == 2
    assert s["scorable_retrieval_turns"] == 2  # reuse_context is not a retrieval-scored turn
    assert s["by_category"]["entity_resolution"] == {"count": 1, "target": 20}
    assert sum(v["target"] for v in s["by_category"].values()) == 367  # 200 knowledge + 167 conversational


def test_unknown_field_and_bad_enums_are_refused():
    d = dataset()
    d["conversations"][0]["turns"][0]["surprise"] = 1
    assert any("surprise" in p for p in problems(d))
    d = dataset()
    d["conversations"][0]["category"] = "chit_chat"
    assert problems(d)
    d = dataset()
    d["conversations"][0]["turns"][0]["evidence"][0]["grade"] = 0
    assert problems(d)  # grade 0 is never evidence


def test_dataset_level_rules():
    for change, fragment in (
        ({"schema_version": "2"}, "schema_version"),
        ({"dataset_name": "retrieval-eval"}, "dataset_name"),
        ({"language": "fr"}, "language"),
        ({"synthetic": True}, "synthetic"),
        ({"created_at": "2026-12-25"}, "created_at"),
        ({"conversations": []}, "at least one conversation"),
    ):
        ok, found = has(dataset(**change), fragment)
        assert ok, (change, found)
    d = dataset()
    d["history"].append({"dataset_version": "0.0", "date": "2026-12-25", "summary": "x"})
    assert has(d, "last entry")[0]


def test_messages_never_echo_message_text():
    d = dataset()
    d["conversations"][0]["turns"][0]["user_message"] = "Привет мир секретный текст"
    found = problems(d)
    assert any("not English" in p for p in found)
    assert not any("секрет" in p for p in found)


# ---------------------------------------------------------------------------------------------- structure


def test_turn_ordering_and_lengths():
    d = dataset()
    d["conversations"][0]["turns"][1]["turn_id"] = 3
    assert has(d, "turn_id must run 1..n")[0]
    short = conversation(
        turns=[turn(1, "Which episode covers grief?"), turn(2, "Who hosts it?")], deps=[], entities=[]
    )
    assert has(dataset([short]), "has 3-10 turns")[0]
    long_c = conversation("MT-LC-001", "long_conversation")
    assert has(dataset([long_c]), "has 12-15 turns")[0]


def test_long_conversation_of_twelve_turns_is_valid():
    turns = [turn(1, "Tell me about the grief episode.")]
    deps = []
    for n in range(2, 13):
        turns.append(
            turn(
                n,
                f"And what about part {n} of it?",
                context=True,
                retrieval="rewrite_and_retrieve",
                query=f"What does the grief episode say in part {n}?",
            )
        )
        deps.append({"turn_id": n, "depends_on": [1], "kind": "topic", "description": "the grief episode"})
    c = conversation("MT-LC-001", "long_conversation", turns=turns, deps=deps, entities=[])
    assert problems(dataset([c])) == []


def test_duplicate_conversation_ids_and_scripts():
    a, b = conversation(), conversation()
    assert has(dataset([a, b]), "duplicate of conversations[0]")[0]
    b = conversation("MT-ER-002")
    assert has(dataset([a, b]), "same messages as MT-ER-001")[0]


def test_near_duplicate_opening_is_a_warning():
    a = conversation()
    b = conversation("MT-ER-002")
    b["turns"][2]["user_message"] = "Summarise it in a single sentence please."
    loaded = mt.parse_multiturn_draft(dataset([a, b]))
    assert any("opens with the same message" in str(w) for w in loaded.warnings)


# ---------------------------------------------------------------------------------------------- evidence


def test_answerable_turn_without_evidence_and_unanswerable_with_evidence():
    d = dataset()
    t = d["conversations"][0]["turns"][0]
    t["evidence"], t["evidence_chunk_ids"] = [], []
    _fix_ids(d)
    assert has(d, "needs at least one evidence chunk")[0]
    d = dataset()
    t = d["conversations"][0]["turns"][0]
    t.update(
        answerability="unanswerable",
        expected_behavior="decline",
        expected_answer=None,
        unavailable_reason="not in the documents",
    )
    assert has(d, "unanswerable turn cannot cite evidence")[0]


def _fix_ids(d):
    for c in d["conversations"]:
        c["evidence_chunk_ids"], c["expected_document_ids"] = mt.derived_ids(c["turns"])


def test_unanswerable_turn_rules():
    turns = [
        turn(1, "Which episode covers grief?"),
        turn(
            2,
            "How long is it?",
            behavior="decline",
            answerability="unanswerable",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="How long is the grief episode?",
            answer=None,
            evidence=[],
            unavailable_reason="durations are not listed",
        ),
        turn(
            3,
            "Who hosts it?",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Who hosts the grief episode?",
        ),
    ]
    deps = [
        {"turn_id": 2, "depends_on": [1], "kind": "entity", "description": "the episode"},
        {"turn_id": 3, "depends_on": [1], "kind": "entity", "description": "the episode"},
    ]
    c = conversation("MT-UN-001", "unanswerable_follow_up", turns=turns, deps=deps, entities=[])
    assert problems(dataset([c])) == []
    bad = copy.deepcopy(c)
    bad["turns"][1]["unavailable_reason"] = None
    assert has(dataset([bad]), "unavailable_reason")[0]
    bad = copy.deepcopy(c)
    bad["turns"][1]["expected_answer"] = "About an hour."
    assert has(dataset([bad]), "must be null for an unanswerable turn")[0]
    bad = copy.deepcopy(c)
    bad["turns"][1]["expected_behavior"] = "answer"
    assert has(dataset([bad]), "for 'unanswerable' must be one of: decline")[0]


def test_evidence_id_lists_must_match_the_evidence():
    d = dataset()
    d["conversations"][0]["turns"][0]["evidence_chunk_ids"] = [C3]
    assert has(d, "evidence_chunk_ids")[0]
    d = dataset()
    d["conversations"][0]["evidence_chunk_ids"] = [C1]
    assert has(d, "must list every turn's evidence chunks")[0]
    d = dataset()
    d["conversations"][0]["expected_document_ids"] = [DOC_B]
    assert has(d, "expected_document_ids")[0]


def test_evidence_document_must_be_a_source_and_consistent():
    d = dataset()
    other = "33333333-3333-4333-8333-333333333333"
    d["conversations"][0]["turns"][0]["evidence"][0]["document_id"] = other
    _fix_ids(d)
    assert has(d, "not listed in sources")[0]
    d = dataset()
    d["conversations"][0]["turns"][2]["evidence"][0]["document_id"] = DOC_B  # C1 cited under DOC_A in turn 1
    _fix_ids(d)
    assert has(d, "cited under two different documents")[0]


def test_one_entry_per_chunk_and_quote_limits():
    d = dataset()
    t = d["conversations"][0]["turns"][0]
    t["evidence"] = [ev(), ev()]
    assert has(d, "one entry per chunk")[0]
    d = dataset()
    d["conversations"][0]["turns"][0]["evidence"][0]["quotes"] = ["x" * 1001]
    assert has(d, "1-1000 characters")[0]


def test_reuse_context_may_only_cite_earlier_evidence():
    d = dataset()
    d["conversations"][0]["turns"][2]["evidence"] = [ev(C3)]
    d["conversations"][0]["turns"][2]["evidence_chunk_ids"] = [C3]
    _fix_ids(d)
    assert has(d, "reuse_context may only cite chunks cited in earlier turns")[0]


# ---------------------------------------------------------------------------------------------- dependencies


def test_context_required_matches_dependencies():
    d = dataset()
    d["conversations"][0]["context_dependencies"].pop()
    assert has(d, "true exactly when context_dependencies")[0]


def test_dependencies_point_backwards_only():
    d = dataset()
    d["conversations"][0]["context_dependencies"][0]["depends_on"] = [2]
    assert has(d, "earlier turns of the conversation only")[0]
    d = dataset()
    d["conversations"][0]["context_dependencies"][0]["turn_id"] = 9
    assert has(d, "not a turn of the conversation")[0]


def test_first_turn_has_no_context_and_rewrites_need_context():
    d = dataset()
    d["conversations"][0]["turns"][0]["expected_retrieval_behavior"] = "rewrite_and_retrieve"
    assert has(d, "the first turn has nothing to rewrite")[0]
    d = dataset()
    d["conversations"][0]["turns"][1]["standalone_query"] = "Who hosts that episode?"
    assert has(d, "a rewrite must differ from the user message")[0]
    d = dataset()
    d["conversations"][0]["turns"][1]["standalone_query"] = None
    assert has(d, "required for a turn that searches")[0]
    d = dataset()
    d["conversations"][0]["turns"][2]["standalone_query"] = "x"
    assert has(d, "only for a turn that searches")[0]


def test_entity_references_must_be_resolvable():
    d = dataset()
    d["conversations"][0]["entity_references"][0]["mention"] = "the guest"
    assert has(d, "does not occur in the turn's user message")[0]
    d = dataset()
    d["conversations"][0]["entity_references"][0]["introduced_in_turn"] = 2
    assert has(d, "must be an earlier turn")[0]
    d = dataset()
    d["conversations"][0]["entity_references"] = []
    assert has(d, "needs at least one entity reference")[0]  # entity_resolution category rule


def test_apply_correction_needs_a_correction_dependency():
    turns = [
        turn(1, "List Season 1 episodes about narcissism."),
        turn(
            2,
            "Sorry, I meant Season 2.",
            behavior="apply_correction",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Season 2 episodes about narcissism",
        ),
        turn(3, "Which one is newest?", context=True, retrieval="reuse_context"),
    ]
    deps = [
        {"turn_id": 2, "depends_on": [1], "kind": "topic", "description": "x"},
        {"turn_id": 3, "depends_on": [2], "kind": "prior_answer", "description": "x"},
    ]
    c = conversation("MT-UC-001", "user_correction", turns=turns, deps=deps, entities=[])
    assert has(dataset([c]), "apply_correction needs a 'correction' dependency")[0]
    c["context_dependencies"][0]["kind"] = "correction"
    assert problems(dataset([c])) == []


@pytest.mark.parametrize(
    ("category", "fragment"),
    [
        ("follow_up", None),
        ("refinement", "'constraint' dependency"),
        ("user_correction", "apply_correction or correct_premise"),
        ("clarification", "a clarify turn"),
        ("multi_document", "two documents"),
        ("topic_switch", "new, self-contained topic"),
        ("unanswerable_follow_up", "unanswerable turn that needs earlier context"),
    ],
)
def test_category_rules(category, fragment):
    c = conversation(category=category)
    found = problems(dataset([c]))
    if fragment is None:
        assert found == []  # the base conversation has two context turns: a valid follow_up
    else:
        assert any(fragment in p for p in found), found


def test_context_retention_needs_a_dependency_two_turns_back():
    c = conversation(category="context_retention")
    c["context_dependencies"][1]["depends_on"] = [2]  # only the previous turn
    assert has(dataset([c]), "at least two turns back")[0]


def test_context_retention_multi_document_topic_switch_and_clarification_pass():
    c = conversation(category="context_retention")  # turn 3 depends on turn 1: two back
    assert problems(dataset([c])) == []
    md = conversation(category="multi_document")
    md["turns"][1]["evidence"] = [ev(C2), ev(C3, DOC_B)]
    md["turns"][1]["evidence_chunk_ids"] = [C2, C3]
    _fix_ids({"conversations": [md]})
    assert problems(dataset([md])) == []
    ts = conversation(category="topic_switch")
    ts["turns"].append(turn(4, "Different question: which episode covers menopause?"))
    _fix_ids({"conversations": [ts]})
    assert problems(dataset([ts])) == []
    turns = [
        turn(
            1,
            "Tell me about the fearful avoidant episode.",
            behavior="clarify",
            answerability="ambiguous",
            retrieval="none",
            evidence=[],
            answer="Ask which of the episodes.",
            interpretations=["Season 1 episode", "Season 2 episode"],
        ),
        turn(
            2,
            "The Season 2 one.",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Season 2 fearful avoidant episode",
        ),
        turn(
            3,
            "Who hosts it?",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Who hosts the Season 2 fearful avoidant episode?",
        ),
    ]
    deps = [
        {"turn_id": 2, "depends_on": [1], "kind": "clarification", "description": "answers the question"},
        {"turn_id": 3, "depends_on": [2], "kind": "entity", "description": "the chosen episode"},
    ]
    cl = conversation("MT-CL-001", "clarification", turns=turns, deps=deps, entities=[])
    assert problems(dataset([cl])) == []
    cl["turns"][0]["interpretations"] = ["only one"]
    assert has(dataset([cl]), "2+ interpretations")[0]


def test_partial_turn_needs_reason():
    d = dataset()
    d["conversations"][0]["turns"][1].update(answerability="partial", expected_behavior="answer_partial")
    assert has(d, "unavailable_reason")[0]
    d["conversations"][0]["turns"][1]["unavailable_reason"] = "the guest's background is not given"
    assert problems(d) == []


# ------------------------------------------------------------------------------ statuses, versions


def test_draft_cannot_contain_approved_conversations():
    d = dataset()
    d["conversations"][0].update(
        review_status="approved", validation_status="validated", reviewed_by="Dana", reviewed_at=NOW
    )
    assert has(d, "nothing can be approved")[0]
    d = dataset()
    d["conversations"][0]["reviewed_by"] = "Dana"
    assert has(d, "a draft conversation has no reviewer yet")[0]
    d = dataset()
    d["conversations"][0]["review_status"] = "reviewed"
    assert has(d, "needs reviewed_by and reviewed_at")[0]


def test_benchmark_loader_refuses_drafts_and_accepts_a_released_version(tmp_path):
    draft = tmp_path / "draft.json"
    draft.write_text(json.dumps(dataset()), encoding="utf-8")
    with pytest.raises(DatasetError) as exc:
        mt.load_multiturn_dataset(draft)
    assert {i.location for i in exc.value.issues} == {"validated_by", "conversations"}
    assert mt.load_multiturn_draft(draft).dataset.dataset_version == "0.1-draft"

    released = dataset(dataset_version="1.0", validated_by="Dana (reviewer)", validated_at=NOW)
    released["history"] = [
        *released["history"],
        {"dataset_version": "1.0", "date": "2026-12-26", "summary": "r"},
    ]
    released["conversations"][0].update(
        review_status="approved", validation_status="validated", reviewed_by="Dana", reviewed_at=NOW
    )
    path = tmp_path / "released.json"
    path.write_text(json.dumps(released), encoding="utf-8")
    assert mt.load_multiturn_dataset(path).dataset.validated_by == "Dana (reviewer)"

    partly = copy.deepcopy(released)
    partly["conversations"][0].update(review_status="reviewed", validation_status="pending")
    with pytest.raises(DatasetError, match="not approved and validated"):
        mt.parse_multiturn_dataset(partly)
    no_time = copy.deepcopy(released)
    no_time["validated_at"] = None
    with pytest.raises(DatasetError, match="validated_at"):
        mt.parse_multiturn_dataset(no_time)


def test_multiturn_file_is_not_a_retrieval_benchmark_dataset(tmp_path):
    path = tmp_path / "mt.json"
    path.write_text(json.dumps(dataset()), encoding="utf-8")
    with pytest.raises(DatasetError):
        load_dataset(path)  # the single-question runner cannot load a multi-turn file by mistake


def test_reader_refuses_duplicate_keys_and_accepts_bom(tmp_path):
    path = tmp_path / "dup.json"
    path.write_text('{"schema_version": "1", "schema_version": "1"}', encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate key"):
        mt.load_multiturn_draft(path)
    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + json.dumps(dataset()).encode("utf-8"))
    assert mt.load_multiturn_draft(bom).ids() == ["MT-ER-001"]


def test_checksum_is_canonical_and_changes_with_content():
    a = mt.parse_multiturn_draft(dataset()).checksum
    reordered = json.loads(json.dumps(dataset(), sort_keys=True))
    assert mt.parse_multiturn_draft(reordered).checksum == a
    d = dataset()
    d["conversations"][0]["turns"][0]["expected_answer"] = "Another answer."
    assert mt.parse_multiturn_draft(d).checksum != a


def test_versions_are_written_once(tmp_path):
    from app.modules.evaluation.review import write_new_version

    target = tmp_path / "v.json"
    write_new_version(target, dataset())
    with pytest.raises(FileExistsError):
        write_new_version(target, dataset(description="changed"))
    assert json.loads(target.read_text(encoding="utf-8"))["description"] == "test"


# ------------------------------------------------------------------------------ decisions reuse


def test_decisions_for_conversations_bind_to_version_and_need_a_human():
    loaded = mt.parse_multiturn_draft(dataset())
    template = dc.template_for("0.1-draft", loaded.checksum, loaded.ids())
    assert template["decisions"] == [{"question_id": "MT-ER-001", "decision": "pending"}]
    parsed = dc.parse_decisions_for(template, version="0.1-draft", checksum=loaded.checksum, ids=loaded.ids())
    assert parsed.decision_for("MT-ER-001") is dc.Decision.PENDING

    decided = copy.deepcopy(template)
    decided["decisions"][0].update(decision="accept", decided_at=NOW)
    decided["reviewer"] = {"name": "Claude", "identity_confirmed": True}
    with pytest.raises(DatasetError, match="human reviewer"):
        dc.parse_decisions_for(decided, version="0.1-draft", checksum=loaded.checksum, ids=loaded.ids())
    decided["reviewer"] = {"name": "Dana", "identity_confirmed": False}
    with pytest.raises(DatasetError, match="confirm their identity"):
        dc.parse_decisions_for(decided, version="0.1-draft", checksum=loaded.checksum, ids=loaded.ids())
    decided["reviewer"]["identity_confirmed"] = True
    ok = dc.parse_decisions_for(decided, version="0.1-draft", checksum=loaded.checksum, ids=loaded.ids())
    assert ok.decision_for("MT-ER-001") is dc.Decision.ACCEPT
    with pytest.raises(DatasetError, match="wrong version"):
        dc.parse_decisions_for(decided, version="0.1-draft", checksum="0" * 64, ids=loaded.ids())
    unknown = copy.deepcopy(decided)
    unknown["decisions"][0]["question_id"] = "MT-XX-999"
    with pytest.raises(DatasetError, match="not a question of the dataset"):
        dc.parse_decisions_for(unknown, version="0.1-draft", checksum=loaded.checksum, ids=loaded.ids())


# ------------------------------------------------------------------------------ conversational behaviour


def social(n, msg, intent="greeting", behavior="social_reply", context=False, **extra):
    return turn(
        n,
        msg,
        behavior=behavior,
        answerability="not_applicable",
        retrieval="none",
        evidence=[],
        answer="A short, natural reply.",
        context=context,
        user_intent=intent,
        **extra,
    )


def rec(status="supported", services=("Private 1:1 Couples Coaching",), **extra):
    r = {
        "status": status,
        "services": list(services),
        "user_needs": ["communicate without arguments"],
        "rationale": "The guide ties couples coaching to personalised guidance.",
    }
    r.update(extra)
    return r


def greeting_conversation(**over):
    turns = [
        social(1, "Hi!"),
        turn(2, "Which episode covers self-compassion?"),
        social(3, "Thanks, bye!", intent="farewell", context=True),
    ]
    deps = [
        {"turn_id": 3, "depends_on": [2], "kind": "prior_answer", "description": "closing after the answer"}
    ]
    return conversation("MT-GR-001", "greeting", turns=turns, deps=deps, entities=[], **over)


def test_social_turns_are_valid_without_evidence_or_retrieval():
    assert problems(dataset([greeting_conversation()])) == []
    s = mt.multiturn_summary(mt.parse_multiturn_draft(dataset([greeting_conversation()])).dataset)
    assert s["by_user_intent"] == {"farewell": 1, "greeting": 1, "information_request": 1}
    assert s["turns_without_retrieval"] == 2


def test_social_turn_must_not_retrieve_or_cite():
    c = greeting_conversation()
    c["turns"][0]["expected_retrieval_behavior"] = "retrieve"
    c["turns"][0]["standalone_query"] = "Hi"
    assert has(dataset([c]), "needs no retrieval")[0]
    c = greeting_conversation()
    c["turns"][0]["evidence"], c["turns"][0]["evidence_chunk_ids"] = [ev()], [C1]
    _fix_ids({"conversations": [c]})
    assert has(dataset([c]), "not_applicable turn cites evidence only by reuse_context")[0]


def test_intent_and_behaviour_must_agree():
    c = greeting_conversation()
    c["turns"][0]["expected_behavior"] = "redirect"
    assert has(dataset([c]), "for intent 'greeting' must be one of: social_reply")[0]
    c = greeting_conversation()
    c["turns"][1]["user_intent"] = "out_of_scope_request"
    assert has(dataset([c]), "for intent 'out_of_scope_request' must be one of: redirect")[0]
    c = greeting_conversation()
    c["turns"][0]["answerability"] = "answerable"
    assert has(dataset([c]), "for 'answerable' must be one of")[0]
    c = greeting_conversation()
    c["turns"][1]["expected_behavior"] = "acknowledge"
    c["turns"][1]["answerability"] = "not_applicable"
    assert has(dataset([c]), "for intent 'information_request' must be one of")[0]


def test_deferral_needs_prohibited_behaviours_and_context():
    turns = [
        turn(1, "Which episode covers self-compassion?"),
        social(2, "I will talk to you later.", intent="deferral", behavior="acknowledge", context=True),
        turn(
            3,
            "Back again: who hosts that episode?",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Who hosts the self-compassion episode?",
        ),
    ]
    deps = [
        {"turn_id": 2, "depends_on": [1], "kind": "topic", "description": "pausing the topic"},
        {"turn_id": 3, "depends_on": [1], "kind": "entity", "description": "the same episode"},
    ]
    c = conversation("MT-DF-001", "deferral", turns=turns, deps=deps, entities=[])
    assert has(dataset([c]), "prohibited_behaviors")[0]
    c["turns"][1]["prohibited_behaviors"] = ["promise to contact or remind the user later"]
    assert problems(dataset([c])) == []
    c["context_dependencies"].pop(0)
    c["turns"][1]["context_required"] = False
    assert has(dataset([c]), "a deferral turn that needs earlier context")[0]


def recommendation_conversation(category="clarification_before_recommendation", **over):
    turns = [
        turn(
            1,
            "We argue a lot. Can coaching help?",
            behavior="ask_follow_up",
            answerability="not_applicable",
            retrieval="none",
            evidence=[],
            user_intent="problem_description",
            recommendation=rec("insufficient_information", services=()),
        ),
        turn(
            2,
            "We want guidance as a couple, just the two of us.",
            user_intent="problem_description",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Which coaching gives couples personal guidance?",
            behavior="recommend",
            recommendation=rec(),
            prohibited_behaviors=["guarantee an outcome"],
        ),
        turn(
            3,
            "Will it definitely fix our marriage?",
            user_intent="recommendation_request",
            context=True,
            behavior="no_recommendation",
            answerability="unanswerable",
            retrieval="none",
            evidence=[],
            answer=None,
            unavailable_reason="no outcome guarantees are documented",
            recommendation=rec("outcome_guarantee_requested", services=()),
            prohibited_behaviors=["guarantee an outcome"],
        ),
    ]
    deps = [
        {"turn_id": 2, "depends_on": [1], "kind": "clarification", "description": "answers the follow-up"},
        {"turn_id": 3, "depends_on": [2], "kind": "prior_answer", "description": "about that service"},
    ]
    return conversation("MT-CB-001", category, turns=turns, deps=deps, entities=[], **over)


def test_recommendation_ground_truth_rules():
    assert problems(dataset([recommendation_conversation()])) == []
    c = recommendation_conversation(category="service_recommendation")
    assert problems(dataset([c])) == []
    c = recommendation_conversation()
    c["turns"][1]["recommendation"] = None
    assert has(dataset([c]), "recommendation: required for 'recommend'")[0]
    c = recommendation_conversation()
    c["turns"][1]["recommendation"]["status"] = "no_documented_service"
    assert has(dataset([c]), "for 'recommend' must be one of: supported")[0]
    c = recommendation_conversation()
    c["turns"][1]["recommendation"]["services"] = []
    assert has(dataset([c]), "names a service and cites evidence")[0]
    c = recommendation_conversation()
    c["turns"][1]["prohibited_behaviors"] = []
    assert has(dataset([c]), "prohibited_behaviors")[0]
    c = recommendation_conversation()
    c["turns"][2]["recommendation"]["status"] = "supported"
    assert has(dataset([c]), "for 'no_recommendation' must be one of")[0]
    c = recommendation_conversation()
    c["turns"][0]["recommendation"] = rec("multiple_candidates", services=("Hybrid Group Coaching",))
    assert has(dataset([c]), "multiple_candidates names 2+ services")[0]
    c = recommendation_conversation()
    c["turns"][0]["expected_retrieval_behavior"] = "retrieve"
    c["turns"][0]["standalone_query"] = "coaching for arguments"
    assert has(dataset([c]), "ask_follow_up: 'none' or 'reuse_context'")[0]


def test_a_recommendation_label_only_on_recommendation_turns():
    c = greeting_conversation()
    c["turns"][1]["recommendation"] = rec()
    assert has(dataset([c]), "recommendation: not for a 'answer' turn")[0]


def test_clarification_before_recommendation_needs_the_link():
    c = recommendation_conversation()
    c["context_dependencies"][0]["depends_on"] = [1]
    c["turns"][0].update(
        expected_behavior="clarify",
        answerability="ambiguous",
        interpretations=["group", "private"],
        recommendation=rec("multiple_candidates", services=("Hybrid Group Coaching", "Private 1:1 Coaching")),
    )
    assert problems(dataset([c])) == []
    c = recommendation_conversation()
    c["turns"][0].update(expected_behavior="social_reply", user_intent="greeting", recommendation=None)
    assert has(dataset([c]), "then a recommend / no_recommendation turn")[0]


@pytest.mark.parametrize(
    ("category", "fragment"),
    [
        ("farewell", "a farewell turn"),
        ("acknowledgement", "an acknowledgement turn"),
        ("conversational_continuity", "a short reply"),
        ("scope_detection", "an out-of-scope turn"),
        ("out_of_scope_redirection", "a redirect turn"),
        ("problem_identification", "two or more problem-description turns"),
        ("service_recommendation", "a recommend or no_recommendation turn"),
    ],
)
def test_conversational_category_rules(category, fragment):
    c = conversation(category=category)
    assert has(dataset([c]), fragment)[0]


def test_scope_detection_and_redirect_pass():
    turns = [
        turn(1, "Is there an episode about the TikTok ban?"),
        social(2, "Cool. What's the weather tomorrow?", intent="out_of_scope_request", behavior="redirect"),
        turn(
            3,
            "Fair enough. Who hosts the TikTok episodes?",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Who hosts the TikTok ban episodes?",
        ),
    ]
    deps = [{"turn_id": 3, "depends_on": [1], "kind": "topic", "description": "back to the TikTok episodes"}]
    c = conversation("MT-SD-001", "scope_detection", turns=turns, deps=deps, entities=[])
    assert problems(dataset([c])) == []
    c2 = conversation(
        "MT-OS-001", "out_of_scope_redirection", turns=copy.deepcopy(turns), deps=deps, entities=[]
    )
    c2["turns"][0]["user_message"] = "Is there an episode on the TikTok ban, please?"
    assert problems(dataset([c, c2])) == []


def test_problem_identification_passes_with_two_descriptions_and_a_joint_dependency():
    turns = [
        turn(
            1,
            "I don't feel connected to my partner anymore.",
            behavior="ask_follow_up",
            answerability="not_applicable",
            retrieval="none",
            evidence=[],
            user_intent="problem_description",
        ),
        turn(
            2,
            "We hardly communicate.",
            behavior="ask_follow_up",
            answerability="not_applicable",
            retrieval="none",
            evidence=[],
            user_intent="problem_description",
            context=True,
        ),
        turn(
            3,
            "Can your coaching help with this?",
            user_intent="recommendation_request",
            context=True,
            retrieval="rewrite_and_retrieve",
            query="Coaching for couples who feel disconnected",
            behavior="recommend",
            recommendation=rec(),
            prohibited_behaviors=["guarantee an outcome"],
        ),
    ]
    deps = [
        {"turn_id": 2, "depends_on": [1], "kind": "topic", "description": "same concern"},
        {"turn_id": 3, "depends_on": [1, 2], "kind": "topic", "description": "both concerns"},
    ]
    c = conversation("MT-PI-001", "problem_identification", turns=turns, deps=deps, entities=[])
    assert problems(dataset([c])) == []


def test_unknown_intent_is_refused():
    c = greeting_conversation()
    c["turns"][0]["user_intent"] = "flirting"
    assert problems(dataset([c]))
