# -*- coding: utf-8 -*-
"""
ゲーム記録のデータベース (SQLite) ― 計測対応版。決定メモ§4に対応。

研究用に6つのテーブルを持つ:
  games       … ゲーム単位 (構成と結果 + 実験条件・計測)
  players     … プレイヤー単位 (役割・投票・正誤)
  messages    … 会話ログ (質問と返し + タイピング計測)
  annotations … 発言への注釈 (どの発言が決め手/違和感か)
  surveys     … アンケート (ゲーム全体への任意回答)
  votes       … 判定票 (チャット戦: 誰が誰を人間/AIと判定したか)

アップグレードでの追加列 (どれも「後から遡って埋められない」ため最優先で追加):
  messages.char_count         … 本文の文字数 (全ターン)
  messages.compose_time_ms    … フォーカス→送信の実時間 (人間ターンのみ)
  messages.displayed_delay_ms … 挿入した応答遅延 (AIターンのみ)
  games.ground_truth_identity … 'ai' / 'human' (正体ドローの結果)
  games.backfilled            … 人間ドローだがAI補填した場合 1
  games.queue_wait_ms         … 実際の待ち時間 (質問者側)
  games.ai_switch_deadline_ms … 引いたW (クイックのみ)
  games.prompt_version        … 使用したAIプロンプトの版 (v0, v1, ...)
  games.delay_model_version   … 使用した遅延モデルの版
  games.assignment_mode       … 'random'(本番: αドロー) / 'forced'(プロトタイプ: 直接割当)
  games.debriefed             … 根源公開(手がかり開示)を見せた場合 1
  games.game_config           … ホストが選んだ設定とAI長さ計算の根拠 (JSON。チャット戦)

init_db() は新規作成と既存DBの自動マイグレーションの両方を行う(冪等)。
"""

import sqlite3
import json
import csv
import os
from datetime import datetime, timezone

DB_PATH = os.environ.get("GAME_DB_PATH", "game_data.db")


def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


# 既存DBへ足す列の一覧 (テーブル, 列名, 型と制約)。冪等マイグレーションに使う。
_MIGRATION_COLUMNS = [
    ("players",  "judged_as",             "TEXT"),     # 判定者がこの人に付けたラベル ('ai'/'human')
    ("players",  "persona",               "TEXT"),     # 配役モードの役柄
    ("players",  "alias",                 "TEXT"),     # ゲーム中の匿名表示名 (A/B/C...)
    ("messages", "char_count",            "INTEGER"),
    ("messages", "compose_time_ms",       "INTEGER"),
    ("messages", "displayed_delay_ms",    "INTEGER"),
    ("games",    "ground_truth_identity", "TEXT"),
    ("games",    "backfilled",            "INTEGER DEFAULT 0"),
    ("games",    "queue_wait_ms",         "INTEGER"),
    ("games",    "ai_switch_deadline_ms", "INTEGER"),
    ("games",    "prompt_version",        "TEXT"),
    ("games",    "delay_model_version",   "TEXT"),
    ("games",    "assignment_mode",       "TEXT"),
    ("games",    "debriefed",             "INTEGER DEFAULT 0"),
    ("games",    "game_config",           "TEXT"),
    ("surveys",  "target_id",             "TEXT"),     # 回答の対象 player_id (グループの判定理由)
    # --- 変更1: 入力フィルタ / AI出力の除外印 (旧データは NULL のまま) ---
    ("games",    "ng_dict_hash",          "TEXT"),     # 使用したNG辞書の SHA-256
    ("games",    "analysis_excluded",     "INTEGER"),  # 1=解析から除外すべきゲーム
    ("games",    "exclusion_reason",      "TEXT"),     # safety_block / api_fallback / no_api_key (カンマ区切り)
    ("messages", "generation_error",      "TEXT"),     # AI発言が本物の生成でない場合の理由
    # --- 変更2: 回答の一斉表示 (旧データは NULL のまま) ---
    ("messages", "timed_out",             "INTEGER"),  # 一斉表示で時間切れ=1 (一斉表示以外は NULL)
    ("messages", "timeout_forced",        "INTEGER"),  # AIにわざと起こした時間切れ=1
    ("games",    "reveal_mode",           "TEXT"),     # as_ready / timed_reveal / chat_round
    ("games",    "turn_time_limit",       "INTEGER"),  # 一斉表示・チャットの制限時間(秒)
    ("games",    "p_ai_timeout",          "REAL"),     # 一斉表示でAIに時間切れを起こす確率
    ("games",    "answers_visible",       "INTEGER"),  # 回答者が他の回答者の回答を見られたか 1/0
]

# 入力フィルタではじいた入力の理由
BLOCK_IDENTITY = "identity_question"   # 相手の正体を聞く質問 (書き直してもらう)
BLOCK_NG = "ng_word"                   # NGワードに当たった送信
BLOCK_NG_DRAFT = "ng_draft"            # NGワードに当たった下書き (チャット戦)
_NG_REASONS = (BLOCK_NG, BLOCK_NG_DRAFT)


def init_db():
    """テーブルを作成し、既存DBなら不足列を足す (どちらも冪等)。"""
    with _conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS games (
            game_id      TEXT PRIMARY KEY,
            created_at   TEXT NOT NULL,
            entry_type   TEXT,
            player_count INTEGER,
            ai_present   INTEGER,
            ai_count     INTEGER,
            ai_model     TEXT,
            result       TEXT,
            ground_truth_identity TEXT,
            backfilled            INTEGER DEFAULT 0,
            queue_wait_ms         INTEGER,
            ai_switch_deadline_ms INTEGER,
            prompt_version        TEXT,
            delay_model_version   TEXT,
            assignment_mode       TEXT,
            debriefed             INTEGER DEFAULT 0,
            game_config           TEXT
        );

        CREATE TABLE IF NOT EXISTS players (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id     TEXT NOT NULL,
            player_id   TEXT,               -- 各プレイヤー固有のID
            role        TEXT,               -- human / ai / human_as_ai
            vote_target TEXT,               -- 投票先の player_id
            correct     INTEGER,            -- 投票が当たったか 0/1 (AIはNULL)
            judged_as   TEXT,               -- 判定者が付けたラベル (グループ)
            persona     TEXT,               -- 配役モードの役柄
            alias       TEXT,               -- 匿名表示名 (A/B/C...)
            FOREIGN KEY (game_id) REFERENCES games(game_id)
        );

        CREATE TABLE IF NOT EXISTS messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id    TEXT NOT NULL,
            turn       INTEGER,
            speaker_id TEXT,                -- 発言者の player_id
            kind       TEXT,                -- question / answer
            reply_to   INTEGER,             -- 回答のとき、元の質問メッセージのid
            content    TEXT,
            created_at TEXT,
            char_count         INTEGER,     -- 本文の文字数 (全ターン)
            compose_time_ms    INTEGER,     -- フォーカス→送信の実時間 (人間のみ)
            displayed_delay_ms INTEGER,     -- 挿入した応答遅延 (AIのみ)
            FOREIGN KEY (game_id)  REFERENCES games(game_id),
            FOREIGN KEY (reply_to) REFERENCES messages(id)
        );

        CREATE TABLE IF NOT EXISTS annotations (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id      TEXT NOT NULL,
            message_id   INTEGER NOT NULL,  -- どの発言への注釈か
            annotator_id TEXT,              -- 注釈したプレイヤーのID
            kind         TEXT,              -- decisive(決め手) / suspicious(違和感) / natural(自然) など
            free_text    TEXT,              -- 「ここがこう違った」の自由記述
            FOREIGN KEY (game_id)    REFERENCES games(game_id),
            FOREIGN KEY (message_id) REFERENCES messages(id)
        );

        CREATE TABLE IF NOT EXISTS surveys (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id       TEXT NOT NULL,
            respondent_id TEXT,
            confidence    INTEGER,
            basis         TEXT,
            free_text     TEXT,
            target_id     TEXT,             -- 対象の player_id (グループ: 誰についての理由か)
            FOREIGN KEY (game_id) REFERENCES games(game_id)
        );

        CREATE TABLE IF NOT EXISTS votes (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id   TEXT NOT NULL,
            voter_id  TEXT,                 -- 判定した人の player_id
            target_id TEXT,                 -- 判定された人の player_id
            label     TEXT,                 -- 'ai' / 'human'
            FOREIGN KEY (game_id) REFERENCES games(game_id)
        );

        -- 入力フィルタではじいた入力。games 行は終局時にしか作られないため外部キーは張らない
        CREATE TABLE IF NOT EXISTS blocked_inputs (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id      TEXT,
            turn         INTEGER,
            created_at   TEXT,
            raw_text     TEXT,
            ng_dict_hash TEXT,
            reason       TEXT,              -- identity_question / ng_word / ng_draft
            source       TEXT,              -- question / answer / post / proposal / draft
            match_kind   TEXT               -- NGのとき word / sentence
        );

        -- 変更3: 同意の記録 (同意1回につき1行)。個人を特定する情報は持たない
        CREATE TABLE IF NOT EXISTS consents (
            consent_id      TEXT PRIMARY KEY,  -- ランダム (Cookie に入れて再表示を省く)
            consent_version TEXT,              -- 規約の版 (CONSENT_VERSION)
            text_hash       TEXT,              -- 表示した規約本文の SHA-256
            consented_at    TEXT,
            age_confirmed   INTEGER,           -- 「18歳以上です」にチェック
            terms_agreed    INTEGER            -- 「同意します」にチェック
        );

        -- 変更3: どの同意に基づいて、どのゲームに、どのプレイヤーとして参加したか
        --   (Cookie で同意画面を省いた参加も必ず1行書く)
        CREATE TABLE IF NOT EXISTS consent_links (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            consent_id TEXT NOT NULL,
            game_id    TEXT,
            player_id  TEXT,                   -- p_asker / p_answerer / p_judge / p_プレイヤーA ...
            role       TEXT,                   -- host / guest
            linked_at  TEXT
        );

        -- 変更3: 招待リンク。トークン本体は保存せず SHA-256 のみ
        CREATE TABLE IF NOT EXISTS invite_tokens (
            token_hash TEXT PRIMARY KEY,
            kind       TEXT,                   -- private / group
            mode       TEXT,                   -- human / shuffle / panel / chat
            created_at TEXT,
            expires_at TEXT,
            use_count  INTEGER DEFAULT 0,      -- 合言葉まで通って参加できた回数
            revoked_at TEXT,                   -- 再発行で無効にした時刻
            game_id    TEXT                    -- 開始したゲーム
        );
        """)
        # --- 既存DBの自動マイグレーション (冪等) ---
        for table, col, decl in _MIGRATION_COLUMNS:
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def _now():
    return datetime.now(timezone.utc).isoformat()


def save_game(game_id, entry_type, player_count, ai_present,
              ai_count, ai_model, result,
              ground_truth_identity=None, backfilled=False,
              queue_wait_ms=None, ai_switch_deadline_ms=None,
              prompt_version=None, delay_model_version=None,
              assignment_mode=None, debriefed=False, game_config=None,
              ng_dict_hash=None, analysis_excluded=0, exclusion_reason=None,
              reveal_mode=None, turn_time_limit=None, p_ai_timeout=None,
              answers_visible=None):
    with _conn() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO games
               (game_id, created_at, entry_type, player_count,
                ai_present, ai_count, ai_model, result,
                ground_truth_identity, backfilled, queue_wait_ms,
                ai_switch_deadline_ms, prompt_version, delay_model_version,
                assignment_mode, debriefed, game_config,
                ng_dict_hash, analysis_excluded, exclusion_reason,
                reveal_mode, turn_time_limit, p_ai_timeout, answers_visible)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (game_id, _now(), entry_type, player_count,
             int(ai_present), ai_count, ai_model, result,
             ground_truth_identity, int(backfilled), queue_wait_ms,
             ai_switch_deadline_ms, prompt_version, delay_model_version,
             assignment_mode, int(debriefed), game_config,
             ng_dict_hash, int(analysis_excluded), exclusion_reason,
             reveal_mode, turn_time_limit, p_ai_timeout,
             None if answers_visible is None else int(bool(answers_visible))),
        )


def save_player(game_id, player_id, role, vote_target, correct,
                judged_as=None, persona=None, alias=None):
    with _conn() as conn:
        conn.execute(
            """INSERT INTO players
               (game_id, player_id, role, vote_target, correct,
                judged_as, persona, alias)
               VALUES (?,?,?,?,?,?,?,?)""",
            (game_id, player_id, role, vote_target,
             None if correct is None else int(correct),
             judged_as, persona, alias),
        )


def save_message(game_id, turn, speaker_id, kind, content, reply_to=None,
                 char_count=None, compose_time_ms=None,
                 displayed_delay_ms=None, generation_error=None,
                 timed_out=None, timeout_forced=None):
    """
    発言を保存し、その行のid(message_id)を返す。
    回答を保存するときは reply_to に元の質問のidを渡すと、質問と回答が紐づく。
    char_count は省略時に len(content) で自動計算する。
    generation_error: AI発言が本物の生成でないとき (safety_block / api_fallback /
      no_api_key)。
    timed_out / timeout_forced: 一斉表示モードの時間切れ (それ以外は None)。
    safety_block と時間切れは本文を表示していないので char_count=0 にする。
    """
    if char_count is None and content is not None:
        char_count = (0 if generation_error == "safety_block" or timed_out
                      else len(content))
    with _conn() as conn:
        cur = conn.execute(
            """INSERT INTO messages
               (game_id, turn, speaker_id, kind, reply_to, content, created_at,
                char_count, compose_time_ms, displayed_delay_ms,
                generation_error, timed_out, timeout_forced)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (game_id, turn, speaker_id, kind, reply_to, content, _now(),
             char_count, compose_time_ms, displayed_delay_ms,
             generation_error, timed_out, timeout_forced),
        )
        return cur.lastrowid


def save_blocked_input(game_id, turn, raw_text, ng_dict_hash, reason,
                       source, match_kind=None):
    """入力フィルタではじいた入力を1件記録する。"""
    with _conn() as conn:
        conn.execute(
            """INSERT INTO blocked_inputs
               (game_id, turn, created_at, raw_text, ng_dict_hash,
                reason, source, match_kind)
               VALUES (?,?,?,?,?,?,?,?)""",
            (game_id, turn, _now(), raw_text, ng_dict_hash,
             reason, source, match_kind),
        )


def save_consent(consent_id, consent_version, text_hash,
                 age_confirmed, terms_agreed):
    with _conn() as conn:
        conn.execute(
            """INSERT INTO consents
               (consent_id, consent_version, text_hash, consented_at,
                age_confirmed, terms_agreed)
               VALUES (?,?,?,?,?,?)""",
            (consent_id, consent_version, text_hash, _now(),
             int(age_confirmed), int(terms_agreed)),
        )


def consent_valid(consent_id, consent_version):
    """その同意IDが、指定の版で・年齢確認と同意の両方つきで記録されているか。"""
    if not consent_id:
        return False
    with _conn() as conn:
        row = conn.execute(
            """SELECT 1 FROM consents WHERE consent_id=? AND consent_version=?
               AND age_confirmed=1 AND terms_agreed=1""",
            (consent_id, consent_version)).fetchone()
    return row is not None


def save_consent_link(consent_id, game_id, player_id, role):
    with _conn() as conn:
        conn.execute(
            """INSERT INTO consent_links
               (consent_id, game_id, player_id, role, linked_at)
               VALUES (?,?,?,?,?)""",
            (consent_id, game_id, player_id, role, _now()),
        )


def save_invite(token_hash, kind, mode, expires_at_iso):
    with _conn() as conn:
        conn.execute(
            """INSERT INTO invite_tokens
               (token_hash, kind, mode, created_at, expires_at)
               VALUES (?,?,?,?,?)""",
            (token_hash, kind, mode, _now(), expires_at_iso),
        )


def invite_used(token_hash):
    with _conn() as conn:
        conn.execute("UPDATE invite_tokens SET use_count=use_count+1 "
                     "WHERE token_hash=?", (token_hash,))


def invite_revoke(token_hash):
    with _conn() as conn:
        conn.execute("UPDATE invite_tokens SET revoked_at=? "
                     "WHERE token_hash=? AND revoked_at IS NULL",
                     (_now(), token_hash))


def invite_set_game(token_hashes, game_id):
    with _conn() as conn:
        for h in token_hashes:
            conn.execute("UPDATE invite_tokens SET game_id=? WHERE token_hash=?",
                         (game_id, h))


def save_annotation(game_id, message_id, annotator_id, kind, free_text=""):
    """特定の発言への注釈を保存する (決め手/違和感 など)。"""
    with _conn() as conn:
        conn.execute(
            """INSERT INTO annotations
               (game_id, message_id, annotator_id, kind, free_text)
               VALUES (?,?,?,?,?)""",
            (game_id, message_id, annotator_id, kind, free_text),
        )


def save_survey(game_id, respondent_id, confidence, basis, free_text,
                target_id=None):
    """
    アンケートは任意。未回答ならこの関数を呼ばなければよい。
    target_id: グループ戦の判定理由のように「誰について」の回答なら対象の player_id。
    """
    with _conn() as conn:
        conn.execute(
            """INSERT INTO surveys
               (game_id, respondent_id, confidence, basis, free_text, target_id)
               VALUES (?,?,?,?,?,?)""",
            (game_id, respondent_id, confidence, basis, free_text, target_id),
        )


def save_vote(game_id, voter_id, target_id, label):
    """判定票を1件保存する (チャット戦: 判定者が複数いるため players とは別に持つ)。"""
    with _conn() as conn:
        conn.execute(
            """INSERT INTO votes (game_id, voter_id, target_id, label)
               VALUES (?,?,?,?)""",
            (game_id, voter_id, target_id, label),
        )


def mark_debriefed(game_id):
    """根源公開(手がかり開示)を見せたゲームに印を付ける (決定メモ§8)。"""
    with _conn() as conn:
        conn.execute(
            "UPDATE games SET debriefed=1 WHERE game_id=?", (game_id,))


# 書き出し

EXPORT_TABLES = ("games", "players", "messages", "annotations", "surveys",
                 "votes", "consents", "consent_links", "invite_tokens")


def build_export(include_ng_text=False):
    """
    書き出し用の dict を作る (/admin/export と export_json が共用)。
      - 通常のテーブルはそのまま
      - blocked_inputs は「正体を聞く質問」だけを本文ごと入れる。
        NGワードの原文と下書きは入れず、summary に件数だけ出す
      - include_ng_text=True のときだけ、最後に ng_texts (NG原文の一覧) を付ける
        (pull_data.py はこれを別ファイルに分けて保存する)
      - 最後に summary (件数・はじいた入力の内訳・正体を聞く質問の一覧)
    """
    out = {}
    with _conn() as conn:
        for table in EXPORT_TABLES:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            out[table] = [dict(r) for r in rows]
        blocked = [dict(r) for r in conn.execute(
            "SELECT * FROM blocked_inputs ORDER BY id").fetchall()]
    out["blocked_inputs"] = [b for b in blocked if b["reason"] not in _NG_REASONS]
    by_reason = {}
    for b in blocked:
        by_reason[b["reason"]] = by_reason.get(b["reason"], 0) + 1
    if include_ng_text:
        out["ng_texts"] = [b for b in blocked if b["reason"] in _NG_REASONS]
    out["summary"] = {
        "exported_at": _now(),
        "counts": {t: len(out[t]) for t in EXPORT_TABLES},
        "blocked": by_reason,
        "identity_questions": [
            {"game_id": b["game_id"], "turn": b["turn"], "source": b["source"],
             "text": b["raw_text"]}
            for b in blocked if b["reason"] == BLOCK_IDENTITY],
    }
    return out


def export_json(path="export.json", include_ng_text=False):
    out = build_export(include_ng_text=include_ng_text)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return path


def export_csv(table, path=None):
    path = path or f"{table}.csv"
    with _conn() as conn:
        rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})")]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(cols)
        for r in rows:
            writer.writerow([r[c] for c in cols])
    return path


if __name__ == "__main__":
    init_db()
    print(f"DB初期化完了: {DB_PATH}")
