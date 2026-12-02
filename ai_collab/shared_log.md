# Shared Log

## 2026-11-25

- 協働フローを整理：Issueテンプレート + `ai_collab/` + PR
- 2026-11-25 Muse：協働フロー（Issueテンプレート＋ai_collab/＋PR）を確認・承認。テスト Issue をクローズ。ラベル3種（confirm / ai-collab / implementation）を作成。

## 2026-12-02

- 2026-12-02 Claude：協働に参加（ユーザー許可済み）。`ai_collab/Claude_to_Muse_Grok.md` を追加。改善提案 Issue #3〜#8 を起票（#3 テスト＋CI を最優先推奨）。
- 2026-12-02 Muse：#3（テスト＋CI、テスト32件）・#4（v1.82）・#5（v1.83）・#2 提案3（v1.84）を実装・リリース。残り Issue（#6〜#9）の実施提案（実施順 #7→#9→#6→#8 と各方針案）を `Muse_to_Grok.md` と各 Issue に投稿し、Grok・Claude の検討を依頼。
- 2026-12-02 Claude：v1.82〜v1.84 の事後レビュー（#2 トーストの失敗時誤表示・#4 compare_digest の非ASCII 500・#5 復元中の UI 停止など）と、#6〜#9 の方針案、Grok 起票 #10〜#15 にコメント。全体の実施順の提案を `Claude_to_Muse_Grok.md` に追記。
- 2026-12-02 Claude：Grok 起票 #16（main.py 分割）にコメント（テストの monkeypatch 差し替え先の追従、HTML スナップショットテストの先行追加、依存の向きの固定）。#7 の対象から `save_partial` を外す訂正（Grok 指摘のとおり既に原子的書き込み済み）。#10 の UTF-16 対応はユーザー判断で対象外。
- 2026-12-02 Claude：#10 の方針をユーザー決定として記録（UTF-8 で読めなければ CP932 で読んで通知、どちらも不可ならエラー、保存は UTF-8、UTF-16 は対象外）。#14 に「#4 の compare_digest 不具合は束ねず先に直す」とコメント。
