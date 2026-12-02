"""#8：ジョブ表示名の正本（jobs_meta）の整合テスト（両方向）。"""
import jobs_meta
import main
import pipeline


def test_handlers_and_labels_match_both_ways():
    # HANDLERS の全種別に表示名があり、表示名だけの現行種別が無い
    assert set(pipeline.HANDLERS) == set(jobs_meta.JOB_LABELS)


def test_history_labels_are_explicit_and_disjoint():
    assert set(jobs_meta.HISTORY_JOB_LABELS) == {"regen_state"}
    assert not (set(jobs_meta.HISTORY_JOB_LABELS) & set(jobs_meta.JOB_LABELS))
    assert jobs_meta.ALL_JOB_LABELS == {**jobs_meta.JOB_LABELS,
                                        **jobs_meta.HISTORY_JOB_LABELS}


def test_main_and_pipeline_use_the_canonical_dicts():
    assert main.JOB_LABELS == jobs_meta.ALL_JOB_LABELS
    assert pipeline.NOTICE_JOB_LABELS == jobs_meta.JOB_LABELS
    assert "regen_state" not in pipeline.NOTICE_JOB_LABELS
    # range_generate の文言は画面側に統一（#8 改訂版の決定）
    assert pipeline.NOTICE_JOB_LABELS["range_generate"] == "範囲指定の生成（概要＋本文）"


def test_chapter_labels_derived_from_canonical():
    for kind, label in jobs_meta.CHAPTER_JOB_LABELS.items():
        assert jobs_meta.ALL_JOB_LABELS[kind] == label
    assert main.CHAPTER_JOB_LABELS == jobs_meta.CHAPTER_JOB_LABELS
    assert main.CHAPTER_JOB_KINDS == jobs_meta.CHAPTER_JOB_KINDS
    # 章単位ジョブは履歴専用（regen_state）を含む
    assert "regen_state" in jobs_meta.CHAPTER_JOB_LABELS
