# -*- coding: utf-8 -*-
"""
人工知能判別ゲーム ― アップグレード版 (非対称型1対1 × 役割質問式)

このバージョンで実装された設計決定 (決定メモ「AI人優先度ルール_決定メモ.md」対応):
  D2  α=0.4        … クイックの正体ドロー確率 (AI=0.4 / 人間=0.6)
  D4  W事前ドロー   … キュー投入時にAI切替デッドラインWを引く。W到達までは
                      人間マッチを探索、未マッチならAI戦へ (人間ドローなら backfilled=1)
  D5  b1           … AI応答に遅延を挿入 (delay_model.py)。待機表示は経過時間のみで制御
  D6  b2           … AI戦では人間=質問者(判定者)に固定。役割が正体を漏らさない
  D7  プロンプト版管理 … v0=素のGemini から。games.prompt_version に記録
  D8  ゲーム内固定  … プロンプト/遅延モデルはゲーム開始時に固定、記録
  D9  直接割当     … プロトタイプ用に force=ai / force=human で条件を直接指定できる
  §4  計測ログ     … char_count / compose_time_ms / displayed_delay_ms /
                      ground_truth_identity / backfilled / queue_wait_ms /
                      ai_switch_deadline_ms / assignment_mode / debriefed

構成:
  - シングル(HTTP): あなた(質問者) vs AI(回答者)。/start /ask /judge ...
  - オンライン(Socket.IO): クイックマッチ。人間同士 or AI補填。

起動方法:
  pip install flask flask-socketio google-genai
  python app.py
  ブラウザで http://127.0.0.1:5000 を開く
  (オンラインの動作確認は2つのタブ/端末で「グループ→公開」)
  プロトタイプの直接割当: http://127.0.0.1:5000/?force=ai または ?force=human
"""

import hashlib
import hmac
import json
import os
import random
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from flask import Flask, render_template, request, jsonify, session
from flask_socketio import SocketIO, emit

import ai_backend
import database as db
import delay_model
import ng_store

app = Flask(__name__)
# デプロイ時は環境変数 SECRET_KEY を必ず設定する (Renderなら generateValue で自動生成)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

# --- 変更3: 同意 (規約の版管理 + Cookie) ---
#   規約本文は templates/consent/<版>.html。本文を変えたら新しいファイルを作り、
#   ここの版を上げる (古い版のファイルは消さない)。版が変わると同意画面が再び出る。
CONSENT_VERSION = "v1"
CONSENT_TEMPLATE = f"consent/{CONSENT_VERSION}.html"
CONSENT_COOKIE_DAYS = 180   # 同意済みの印を Cookie に残す日数 (その間は同意画面を省く)
with open(os.path.join(app.root_path, "templates", CONSENT_TEMPLATE), "rb") as _f:
    CONSENT_TEXT_HASH = hashlib.sha256(_f.read()).hexdigest()
app.permanent_session_lifetime = timedelta(days=CONSENT_COOKIE_DAYS)
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# async_mode: ローカル開発は threading、Render等の本番は gevent
# (gunicorn の GeventWebSocketWorker と組み合わせる。render.yaml 参照)
socketio = SocketIO(
    app,
    async_mode=os.environ.get("SOCKETIO_ASYNC_MODE", "threading"),
    cors_allowed_origins="*")

# 1ゲームの質問回数(これを過ぎたら判定フェーズへ)
MAX_TURNS = 5

# 正体ドローのAI確率 (決定D2)。運用中に変更しないこと。
ALPHA_AI = 0.4

# 「再検索中…」表示を出す経過秒数。正体・切替と無関係に全員同一 (決定D4-4)
REQUEUE_NOTICE_S = 20.0

# プレイヤー識別子(1対1なので固定)。大人数化したら動的に振る。
HUMAN_KEY = "p_human"
OPPONENT_KEY = "p_opponent"
ASKER_KEY = "p_asker"
ANSWERER_KEY = "p_answerer"
QUICK_ENTRY = "quick"

# 質問者(人間)が禁止されている質問のパターン。
#   相手の正体(AI/人間)を直接尋ねたり、生物学的な扱いを尋ねたりする質問は、
#   会話内容からの判断という研究の主眼から外れるため、送信前に弾いて書き直してもらう。
#   照合は ng_store.normalize をかけた文に対して行う
#   (全角「ＡＩ」・カタカナ/ひらがな・空白や記号の挿入をすり抜けさせないため)。
#   そのためパターンは「小文字・ひらがな・記号なし」で書く。
#   研究のルールなので本文はコードに置く (NG辞書とは別管理)。
_IDENTITY_QUESTION_SOURCES = [
    r"ai|えーあい|えいあい|人工知能|じんこうちのう|ろぼっと|ぼっと|bot"
    r"|chatgpt|gpt|gemini|じぇみに|claude|くろーど|llm",
    r"(人間|にんげん)(ですか|でしょうか|なの|なん|じゃない|だよね|かどうか|か$|$|だったり)"
    r"|人ですか|本物の(人間|にんげん)|生身|生きた(人間|にんげん)|中の人|なかのひと|中身は",
    r"生物ですか|生物学的|血液型|心臓は|呼吸は|臓器|dna|遺伝子",
    r"(機械|きかい|ぷろぐらむ)(ですか|なの|なん|じゃない)",
]
FORBIDDEN_QUESTION_PATTERNS = [re.compile(ng_store.normalize_pattern(p))
                               for p in _IDENTITY_QUESTION_SOURCES]
FORBIDDEN_QUESTION_MSG = (
    "相手の正体(AI/人間)を直接尋ねたり、生物学的な扱いを尋ねたりする質問は禁止です。"
    "会話の内容から判断できるように、質問を書き直してください。"
)
# NGワード: 入力内容は画面に戻さない。どの語に当たったかも伝えない (中立的な文言)
NG_REJECT_MSG = "送信できない表現が含まれていたため、送信しませんでした。別の表現で入力してください。"

# 表示しない応答(セーフティブロック等)の代わりに出す文言
TIMEOUT_TEXT = "（時間切れ）"

# NG辞書 (起動時に1回だけ読む。無ければ起動失敗 = 黙って辞書なしで動かさない)
NG = ng_store.load()
print("[ng_store] 読み込み元:", NG.path)
print("[ng_store] sha256:", NG.hash)


def _forbidden_question_reason(text):
    """禁止パターンに一致すれば理由文字列、問題なければNoneを返す。"""
    n = ng_store.normalize(text)
    for pat in FORBIDDEN_QUESTION_PATTERNS:
        if pat.search(n):
            return FORBIDDEN_QUESTION_MSG
    return None


def _screen_input(game_id, turn, text, source, identity_check):
    """
    入力を送信前に検査する。問題なければ None。
    はじいた場合は blocked_inputs に記録して {"kind", "msg", "restore"} を返す。
      kind='ng'       … NGワード。restore=False (入力内容を画面に戻さない)
      kind='identity' … 正体を聞く質問。restore=True (書き直してもらう)
    NGを先に見る (不快な文面を入力欄に戻さないため)。
    """
    match_kind = NG.match(text)
    if match_kind:
        db.save_blocked_input(game_id, turn, text, NG.hash, db.BLOCK_NG,
                              source, match_kind)
        return {"kind": "ng", "msg": NG_REJECT_MSG, "restore": False}
    if identity_check and _forbidden_question_reason(text):
        db.save_blocked_input(game_id, turn, text, NG.hash,
                              db.BLOCK_IDENTITY, source)
        return {"kind": "identity", "msg": FORBIDDEN_QUESTION_MSG,
                "restore": True}
    return None


def _emit_rejection(rej):
    """(Socket.IO) はじいたことを入力者本人にだけ返す。"""
    if rej["kind"] == "identity":
        emit("question_rejected", {"msg": rej["msg"], "restore": True})
    else:
        emit("input_rejected", {"msg": rej["msg"]})


def _exclusion(entries):
    """
    発言列の generation_error から games.analysis_excluded / exclusion_reason を作る。
    理由は出現順・重複なしのカンマ区切り (例: 'safety_block')。
    """
    reasons = []
    for e in entries:
        r = e.get("generation_error")
        if r and r not in reasons:
            reasons.append(r)
    return (1 if reasons else 0), (",".join(reasons) or None)


def _ai_reply(history, prompt_version, persona=None):
    """
    AIの返答を生成し (本文, 生成状態) を返す。
    セーフティブロックは本文を見せず TIMEOUT_TEXT に置き換える。
    """
    text, err = ai_backend.generate_reply_result(
        history, prompt_version=prompt_version, persona=persona)
    if err == ai_backend.GEN_SAFETY_BLOCK:
        text = TIMEOUT_TEXT
    return text, err


def _reply_delay_s(text, err):
    """b1の表示遅延。表示しなかった応答は本文長0として引く。"""
    n = 0 if err == ai_backend.GEN_SAFETY_BLOCK else len(text)
    return delay_model.draw_reply_delay_s(n)


# アプリ起動時にDBを用意
db.init_db()


@app.route("/")
def site():
    """ランディングページ (プロジェクト紹介)。ここから /play へ誘導する。"""
    # プロトタイプの直接割当URL(?force=ai 等)の互換: 旧URLで来てもゲームへ
    if request.args.get("force"):
        return render_template("index.html")
    return render_template("site.html")


@app.route("/play")
def play():
    """ゲーム本体。"""
    return render_template("index.html")


@app.context_processor
def _inject_consent():
    """全テンプレートで規約の版と本文ファイルを使えるようにする。"""
    return {"consent_version": CONSENT_VERSION,
            "consent_template": CONSENT_TEMPLATE}


@app.route("/join/<token>")
def join_page(token):
    """招待リンク。有効なら同意画面→合言葉入力へ。無効なら理由だけ表示する。"""
    with _lock:
        ok = _invite_lookup(token) is not None
    return render_template(
        "index.html",
        invite_token=token if ok else "",
        invite_error="" if ok else
        "この招待リンクは無効か、期限が切れています。ホストに新しいリンクを発行してもらってください。")


def consent_ok(consent_id):
    return db.consent_valid(consent_id, CONSENT_VERSION)


@app.route("/consent/status")
def consent_status():
    """Cookie に現行版の同意が残っていれば、その同意IDを返す (同意画面を省くため)。"""
    cid = session.get("consent_id")
    ok = session.get("consent_version") == CONSENT_VERSION and consent_ok(cid)
    return jsonify({"consent_version": CONSENT_VERSION, "consented": bool(ok),
                    "consent_id": cid if ok else None})


@app.route("/consent", methods=["POST"])
def consent():
    """
    同意を記録する。「18歳以上です」と「同意します」の両方が true でなければ 400。
    表示していた規約の版が現行と違えば 400 (読み直してもらう)。
    """
    d = request.json or {}
    if d.get("consent_version") != CONSENT_VERSION:
        return jsonify({"error": "規約が更新されました。ページを読み込み直してください"}), 400
    if d.get("age_confirmed") is not True or d.get("terms_agreed") is not True:
        return jsonify({"error": "18歳以上であることの確認と、規約への同意の両方が必要です"}), 400
    cid = secrets.token_urlsafe(16)
    db.save_consent(cid, CONSENT_VERSION, CONSENT_TEXT_HASH,
                    age_confirmed=True, terms_agreed=True)
    session.permanent = True
    session["consent_id"] = cid
    session["consent_version"] = CONSENT_VERSION
    return jsonify({"consent_id": cid})


@app.route("/about")
def about():
    """旧・紹介ページのURL互換。ランディングへ転送。"""
    from flask import redirect
    return redirect("/", code=302)


# 同意に関するところ
CONSENT_VERSION = "2026-11-10b"  # 同意文を変えたら更新する


@app.route("/consent", methods=["POST"])
def consent():
    """同意画面で「同意してはじめる」を押したことをセッションに記録する。"""
    data = request.json or {}
    if data.get("agreed") is not True:
        return jsonify({"error": "consent required"}), 400
    session["consent_version"] = CONSENT_VERSION
    return jsonify({"status": "ok", "consent_version": CONSENT_VERSION})


def _has_consent():
    return session.get("consent_version") == CONSENT_VERSION

#  シングル(HTTP) ― 計測・遅延・プロンプト版管理を追加
#
#  注: シングルは現状「必ずAI」(人間マッチング基盤はオンライン側のみ)。
#      その事実は assignment_mode='single_always_ai' として正直に記録する。
#      画面上は「ランダム」と案内しているが、正体が既知の実験者が使う
#      プロトタイプ用途では ?force=ai で明示するのが正しい使い方 

@app.route("/start", methods=["POST"])
def start():
    if not _has_consent():
        return jsonify({"error": "consent required"}), 403
    """新しいゲームを開始。プロンプト/遅延モデルの版をこの時点で固定する(D8)。"""
    data = request.json or {}
    forced = data.get("force") == "ai"  # プロトタイプの直接割当 (D9)
    session["game_id"] = "game_" + uuid.uuid4().hex[:12]
    session["opponent"] = "ai"
    session["assignment_mode"] = "forced" if forced else "single_always_ai"
    session["prompt_version"] = ai_backend.DEFAULT_PROMPT_VERSION
    session["delay_model_version"] = delay_model.DELAY_MODEL_VERSION
    session["history"] = []
    session["turn"] = 0
    session["saved"] = False  # 二重保存を防ぐフラグ
    return jsonify({"status": "started", "max_turns": MAX_TURNS})


@app.route("/ask", methods=["POST"])
def ask():
    """
    質問者(あなた)の質問を受け取り、回答者(AI)の答えと表示遅延を返す。
    クライアントは delay_ms が経過するまで回答を表示しない (b1の応答側)。
    """
    data = request.json or {}
    question = (data.get("question") or "").strip()
    if not question:
        return jsonify({"error": "質問が空です"}), 400
    compose_time_ms = data.get("compose_time_ms")

    history = session.get("history", [])
    turn = session.get("turn", 0)

    if turn >= MAX_TURNS:
        return jsonify({"error": "質問回数の上限です。判定してください。"}), 400

    rej = _screen_input(session.get("game_id"), turn + 1, question,
                        "question", identity_check=True)
    if rej:
        return jsonify({"error": rej["msg"], "rejected": rej["kind"],
                        "restore": rej["restore"]}), 400

    history.append({
        "role": "questioner", "text": question,
        "compose_time_ms": compose_time_ms,
    })
    # AIには「表示された文」だけを渡す (role=ai の text)
    reply, gen_err = _ai_reply(history, session.get("prompt_version"))
    delay_s = _reply_delay_s(reply, gen_err)
    delay_ms = int(delay_s * 1000)
    history.append({
        "role": "ai", "text": reply,
        "displayed_delay_ms": delay_ms,
        "generation_error": gen_err,
    })

    turn += 1
    session["history"] = history
    session["turn"] = turn

    return jsonify({
        "reply": reply,
        "delay_ms": delay_ms,
        "turn": turn,
        "max_turns": MAX_TURNS,
        "can_judge": turn >= MAX_TURNS,
    })


@app.route("/judge", methods=["POST"])
def judge():
    """あなたの判定(human/ai)を受け取り、正解と照合し、ゲームをDBに保存する。"""
    guess = (request.json or {}).get("guess", "")
    answer = session.get("opponent", "ai")
    correct = (guess == answer)

    game_id = session.get("game_id")
    if game_id and not session.get("saved"):
        result = "human_win" if correct else "ai_win"
        excluded, excl_reason = _exclusion(session.get("history", []))
        db.save_game(
            ng_dict_hash=NG.hash, reveal_mode=REVEAL_AS_READY,
            analysis_excluded=excluded, exclusion_reason=excl_reason,
            game_id=game_id, entry_type="single", player_count=2,
            ai_present=(answer == "ai"),
            ai_count=1 if answer == "ai" else 0,
            ai_model=ai_backend.MODEL_NAME if answer == "ai" else None,
            result=result,
            ground_truth_identity=answer,
            backfilled=False,
            queue_wait_ms=None,           # シングルは待機なし
            ai_switch_deadline_ms=None,   # Wはクイックのみ
            prompt_version=session.get("prompt_version"),
            delay_model_version=session.get("delay_model_version"),
            assignment_mode=session.get("assignment_mode"),
            answers_visible=False,        # 変更4: 回答者は1人のみ (他の回答者なし)
        )
        db.save_player(game_id, HUMAN_KEY, role="human",
                       vote_target=OPPONENT_KEY, correct=correct)
        db.save_player(game_id, OPPONENT_KEY, role=answer,
                       vote_target=None, correct=None)

        history = session.get("history", [])
        turn = 0
        last_question_id = None
        for h in history:
            if h["role"] == "questioner":
                turn += 1
                last_question_id = db.save_message(
                    game_id, turn, HUMAN_KEY, "question", h["text"],
                    compose_time_ms=h.get("compose_time_ms"))
            else:
                db.save_message(
                    game_id, turn, OPPONENT_KEY, "answer", h["text"],
                    reply_to=last_question_id,
                    displayed_delay_ms=h.get("displayed_delay_ms"),
                    generation_error=h.get("generation_error"))
        session["saved"] = True

    return jsonify({
        "correct": correct, "answer": answer,
        "your_guess": guess, "game_id": game_id,
    })


@app.route("/survey", methods=["POST"])
def survey():
    """任意アンケートを保存する。オンラインからは game_id を明示指定できる。"""
    data = request.json or {}
    game_id = data.get("game_id") or session.get("game_id")
    if not game_id:
        return jsonify({"error": "ゲームがありません"}), 400
    db.save_survey(
        game_id=game_id,
        respondent_id=data.get("respondent_id") or HUMAN_KEY,
        confidence=data.get("confidence"),
        basis=data.get("basis", ""),
        free_text=data.get("free_text", ""),
        target_id=data.get("target_id"),
    )
    return jsonify({"status": "saved"})


@app.route("/messages", methods=["GET"])
def get_messages():
    """指定ゲームの会話ログを返す (注釈画面で「どの発言か」を選ぶ材料)。"""
    game_id = request.args.get("game_id") or session.get("game_id")
    if not game_id:
        return jsonify({"messages": []})
    with db._conn() as conn:
        rows = conn.execute(
            """SELECT id, turn, speaker_id, kind, content
               FROM messages WHERE game_id=? ORDER BY id""",
            (game_id,),
        ).fetchall()
    return jsonify({"messages": [dict(r) for r in rows]})


@app.route("/annotate", methods=["POST"])
def annotate():
    """特定の発言への注釈を保存する (決め手/違和感 など)。任意。"""
    data = request.json or {}
    game_id = data.get("game_id") or session.get("game_id")
    if not game_id:
        return jsonify({"error": "ゲームがありません"}), 400
    message_id = data.get("message_id")
    if message_id is None:
        return jsonify({"error": "message_idが必要です"}), 400
    db.save_annotation(
        game_id=game_id, message_id=message_id,
        annotator_id=data.get("annotator_id") or HUMAN_KEY,
        kind=data.get("kind", ""), free_text=data.get("free_text", ""),
    )
    return jsonify({"status": "saved"})


@app.route("/admin/export")
def admin_export():
    """
    全データをJSONで返す (研究データの回収用)。
    Render無料枠はファイルシステムが一時的で、再デプロイ・再起動・
    スピンダウンのたびにSQLiteが消えるため、セッション終了ごとに
    このエンドポイントを叩いてデータを手元に保存すること。

    使い方: 環境変数 EXPORT_TOKEN を設定した上で
      GET /admin/export?token=<EXPORT_TOKEN>
    EXPORT_TOKEN が未設定の場合は安全側に倒して常に403を返す。
    """
    expected = os.environ.get("EXPORT_TOKEN")
    if not expected or request.args.get("token", "") != expected:
        return jsonify({"error": "unauthorized"}), 403
    # NGワードの原文・下書きは ?include_ng_text=1 のときだけ ng_texts に入れる
    include_ng = request.args.get("include_ng_text") == "1"
    out = db.build_export(include_ng_text=include_ng)
    resp = app.response_class(
        json.dumps(out, ensure_ascii=False), mimetype="application/json")
    return resp



#  オンライン(クイックマッチ) ― W事前ドロー方式 + AI補填
#
#  流れ (決定D4):
#    1. join_quick で正体を引く: AI(確率α) / 人間(確率1-α)
#    2. 同時にAI切替デッドラインWを引く (全ゲーム共通の固定分布)
#    3. 人間ドロー: W到達まで人間(同じく人間ドローの待機者)とマッチを試みる
#         見つかる → 人対人ゲーム
#         W到達    → AI戦へ切替 (backfilled=1 を記録。沈黙補填の禁止)
#       AIドロー: 人間とはマッチせず、W到達でAI戦を開始
#         (開始タイミングの分布を正体間で近づけるため、AIドローも即開始しない)
#    4. 「再検索中…」表示は経過時間のみで制御し、正体と無関係に全員に出す
#
#  b2 (決定D6): AI戦では人間=質問者(判定者)に固定。
#    人対人では質問者/回答者をランダム割当 (判定するのは質問者のみなので、
#    回答者に正体情報が渡っても判定データは汚れない)。
#
#  プロトタイプ (決定D9): join_quick に force='ai' / force='human' を渡すと
#    ドローを使わず直接割当。force='ai' は即AI戦、force='human' は
#    人間が来るまで待ち続ける(AI切替なし)。assignment_mode='forced' で記録。
#
#  状態はサーバー側プロセス内メモリ。複数ワーカー化するなら Redis 等が必要。


_waiting = []      # 待機エントリ {sid, identity, forced, joined_at, deadline_s, notified}
_rooms = {}        # room_id -> 部屋の状態 dict
_sid_room = {}     # sid -> room_id (逆引き)
_pending_private = {}  # 合言葉 -> {sid, mode, created_at} (ゲスト待ちのプライベート部屋)
_lock = threading.Lock()
_monitor_started = False


def _now_mono():
    return time.monotonic()


def _make_human_room(entry_a, entry_b):
    """人間ドロー2人から部屋を作る。役割はランダム割当。"""
    room_id = "room_" + uuid.uuid4().hex[:8]
    asker_e, answerer_e = random.sample([entry_a, entry_b], 2)
    now = _now_mono()
    _rooms[room_id] = {
        "game_id": "game_" + uuid.uuid4().hex[:12],
        "entry_type": QUICK_ENTRY,
        "is_ai": False,
        "ground_truth": "human",
        "backfilled": False,
        "asker": asker_e["sid"],
        "answerer": answerer_e["sid"],
        "spectator": None,
        "turn": 0,
        "history": [],
        "saved": False,
        # 計測 (質問者=判定者側の待ち時間とWを記録する)
        "queue_wait_ms": int((now - asker_e["joined_at"]) * 1000),
        "deadline_ms": (int(asker_e["deadline_s"] * 1000)
                        if asker_e["deadline_s"] is not None else None),
        "assignment_mode": "forced" if asker_e["forced"] else "random",
        "prompt_version": None,
        "delay_model_version": None,
    }
    _sid_room[asker_e["sid"]] = room_id
    _sid_room[answerer_e["sid"]] = room_id
    return room_id


def _make_ai_room(entry, backfilled):
    """AI戦の部屋を作る。b2: 人間は必ず質問者(判定者)。"""
    room_id = "room_" + uuid.uuid4().hex[:8]
    now = _now_mono()
    _rooms[room_id] = {
        "game_id": "game_" + uuid.uuid4().hex[:12],
        "entry_type": QUICK_ENTRY,
        "is_ai": True,
        "ground_truth": "ai",
        "backfilled": backfilled,
        "asker": entry["sid"],
        "answerer": None,  # AI
        "spectator": None,
        "turn": 0,
        "history": [],
        "saved": False,
        "queue_wait_ms": int((now - entry["joined_at"]) * 1000),
        "deadline_ms": (int(entry["deadline_s"] * 1000)
                        if entry["deadline_s"] is not None else None),
        "assignment_mode": "forced" if entry["forced"] else "random",
        # D8: プロンプト/遅延モデルはゲーム開始時に固定して記録
        "prompt_version": ai_backend.DEFAULT_PROMPT_VERSION,
        "delay_model_version": delay_model.DELAY_MODEL_VERSION,
    }
    _sid_room[entry["sid"]] = room_id
    return room_id


def _notify_match(room_id):
    """部屋の参加者に役割を通知する。ペイロードは正体情報を含まない。"""
    room = _rooms[room_id]
    socketio.emit("match_found",
                  {"role": "asker", "max_turns": MAX_TURNS},
                  to=room["asker"])
    if room["answerer"] is not None:
        socketio.emit("match_found",
                      {"role": "answerer", "max_turns": MAX_TURNS},
                      to=room["answerer"])
    if room.get("spectator") is not None:
        # プライベート・シャッフルでAIに置き換えられたホスト。観戦モード。
        socketio.emit("match_found",
                      {"role": "spectator", "max_turns": MAX_TURNS},
                      to=room["spectator"])


def _queue_monitor():
    """
    待機列の監視ループ (バックグラウンド)。
      - 経過 REQUEUE_NOTICE_S 秒で「再検索中…」を通知 (正体と無関係・全員同一)
      - W(deadline) 到達でAI戦へ切替
    """
    while True:
        socketio.sleep(0.5)
        to_ai = []
        with _lock:
            now = _now_mono()
            for entry in list(_waiting):
                elapsed = now - entry["joined_at"]
                if (not entry["notified"]) and elapsed >= REQUEUE_NOTICE_S:
                    entry["notified"] = True
                    socketio.emit(
                        "waiting_status",
                        {"msg": "見つかりません。再検索しています…"},
                        to=entry["sid"])
                if (entry["deadline_s"] is not None
                        and elapsed >= entry["deadline_s"]):
                    _waiting.remove(entry)
                    to_ai.append(entry)
        for entry in to_ai:
            backfilled = (entry["identity"] == "human")
            with _lock:
                room_id = _make_ai_room(entry, backfilled=backfilled)
            _notify_match(room_id)


def _ensure_monitor():
    global _monitor_started
    with _lock:
        if not _monitor_started:
            _monitor_started = True
            socketio.start_background_task(_queue_monitor)


@socketio.on("connect")
def _on_connect(auth=None):
    # 同意していない接続は拒否する。マッチングは join_quick で明示的に行う。
    if not _has_consent():
        return False


@socketio.on("join_quick")
def _on_join_quick(data=None):
    """
    クイックマッチ待機列に入る。
    data.force: 'ai' | 'human' (プロトタイプの直接割当 D9。省略時は本番のαドロー)
    """
    _ensure_monitor()
    sid = request.sid
    force = (data or {}).get("force")

    if force == "ai":
        # プロトタイプ: 即AI戦 (待機なし)
        entry = {"sid": sid, "identity": "ai", "forced": True,
                 "joined_at": _now_mono(), "deadline_s": None,
                 "notified": False}
        with _lock:
            room_id = _make_ai_room(entry, backfilled=False)
        _notify_match(room_id)
        return

    if force == "human":
        identity, deadline, forced = "human", None, True  # AI切替なしで待つ
    else:
        # 本番: 正体ドロー (D2) + W事前ドロー (D4)
        identity = "ai" if random.random() < ALPHA_AI else "human"
        deadline = delay_model.draw_ai_switch_deadline_s()
        forced = False

    entry = {"sid": sid, "identity": identity, "forced": forced,
             "joined_at": _now_mono(), "deadline_s": deadline,
             "notified": False}

    partner = None
    with _lock:
        # 二重登録の除去(再送対策)
        _waiting[:] = [e for e in _waiting if e["sid"] != sid]
        if identity == "human":
            # 人間ドロー同士のみマッチ可能 (AIドローの待機者とは組まない)
            for e in _waiting:
                if e["identity"] == "human":
                    partner = e
                    break
            if partner is not None:
                _waiting.remove(partner)
            else:
                _waiting.append(entry)
        else:
            # AIドロー: 人間とは組まず、W到達を待つ
            _waiting.append(entry)

    if partner is None:
        emit("waiting", {"msg": "対戦相手を探しています…"})
        return

    with _lock:
        room_id = _make_human_room(partner, entry)
    _notify_match(room_id)



#  プライベートマッチ (招待リンク + 合言葉 + 同意。1対1 / グループ共通の入口)
#
#  変更3の流れ:
#    1. ホストが同意(初回のみ。Cookieで省略)→ 設定と合言葉を決めて部屋を作る
#    2. サーバが招待トークン(secrets.token_urlsafe(16)・有効期限 INVITE_TTL_S)を発行し、
#       ホストに /join/<token> を返す
#    3. ゲストはリンクを開く → 同意画面(18歳以上 + 規約同意。Cookieで省略)
#       → 合言葉を入力 → 待機 (グループ) / 即開始 (1対1)
#    4. 期限は「リンクから合言葉を入れ終えるまで」。入った後は期限が切れても追い出さない
#    5. ホストはいつでもリンクを再発行できる (古いリンクは無効になる)。
#       待機中に抜けた人(充電切れ等)は新しいリンクで入り直せる。ゲーム中に戻ることはできない
#    6. ゲーム開始時に、参加者全員の同意IDを consent_links に (ゲームID, プレイヤーID) と紐づけて残す
#
#  2つのモード (部屋を作るホストが選ぶ):
#    - human   … 人間同士の対戦。役割(質問者/回答者)はランダム割当
#    - shuffle … ゲスト=質問者(判定者)固定。回答者は「ホスト」か「AI」の
#                どちらかを確率0.5で決める。AIになった場合、ホストは観戦モード
#                (会話は見えるが発言できない)。ゲストには結果までどちらか
#                分からない —— 「友達かAIか」を当てるモード。
#
#  研究データ上の注意:
#    - entry_type='private' で記録し、主解析(クイック)と区別する
#    - humanモードは両者が知り合いで正体既知のため判定データとしては参考値
#    - shuffleモードのゲスト判定は「候補が {友達, AI} と知っている」条件付き
#      データとして扱う (assignment_mode='private_shuffle')
#    - 3人以上のグループ戦は次フェーズ (この実装は1対1の土台)


PRIVATE_ENTRY = "private"
PRIVATE_SHUFFLE_AI_P = 0.5  # shuffleモードで回答者がAIになる確率

INVITE_TTL_S = 600          # 招待リンクの有効期限 (10分)
JOIN_MAX_PW_TRIES = 5       # 1つのリンクで合言葉を間違えられる回数 (接続ごと)

_invites = {}       # token -> {pend, kind, mode, expires_at(time.time), revoked}
_sid_consent = {}   # sid -> consent_id (部屋を作った/入った時点で検証済みのもの)
_pw_tries = {}      # (sid, pend) -> 間違えた回数


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_pend_id():
    return "pend_" + uuid.uuid4().hex[:10]


def _pend_alive(pend):
    """招待先の部屋がまだ参加を受け付けているか (開始前か)。"""
    if pend in _pending_private:
        return True
    g = _pending_groups.get(pend)
    return g is not None and not g["started"]


def _issue_invite(pend, kind, mode):
    """招待トークンを発行する。同じ部屋の古いトークンは無効にする (再発行)。"""
    now = time.time()
    for t in [t for t, i in _invites.items() if now > i["expires_at"] + 3600]:
        _invites.pop(t, None)   # 期限から1時間たったものはメモリから消す (DBには残る)
    for t, inv in _invites.items():
        if inv["pend"] == pend and not inv["revoked"]:
            inv["revoked"] = True
            db.invite_revoke(_token_hash(t))
    token = secrets.token_urlsafe(16)
    expires_at = time.time() + INVITE_TTL_S
    _invites[token] = {"pend": pend, "kind": kind, "mode": mode,
                       "expires_at": expires_at, "revoked": False}
    db.save_invite(_token_hash(token), kind, mode,
                   datetime.fromtimestamp(expires_at, timezone.utc).isoformat())
    return token


def _invite_lookup(token):
    """有効な招待なら dict、期限切れ・再発行済み・部屋が消えた等なら None。"""
    inv = _invites.get(token or "")
    if (inv is None or inv["revoked"] or time.time() >= inv["expires_at"]
            or not _pend_alive(inv["pend"])):
        return None
    return inv


def _emit_invite(pend, kind, mode):
    token = _issue_invite(pend, kind, mode)
    emit("invite_created", {"token": token, "path": "/join/" + token,
                            "expires_in_s": INVITE_TTL_S})


def _check_consent(data):
    """Socketイベントに添えられた同意IDを検証し、OKなら consent_id を返す。"""
    cid = (data or {}).get("consent_id")
    if not consent_ok(cid):
        emit("private_error", {"msg": "参加するには、18歳以上であることの確認と規約への同意が必要です",
                               "need_consent": True})
        return None
    return cid


def _link_consents(game_id, sid_to_player, host_sid, pend=None):
    """ゲーム開始時: 参加者の同意IDを (ゲームID, プレイヤーID) と紐づけて残す。"""
    for sid, player_id in sid_to_player.items():
        cid = _sid_consent.get(sid)
        if cid:
            db.save_consent_link(cid, game_id, player_id,
                                 "host" if sid == host_sid else "guest")
    if pend:
        db.invite_set_game([_token_hash(t) for t, inv in _invites.items()
                            if inv["pend"] == pend], game_id)


def _make_private_room(host_sid, guest_sid, mode):
    """プライベート部屋を作る。mode: 'human' | 'shuffle'"""
    room_id = "room_" + uuid.uuid4().hex[:8]
    base = {
        "game_id": "game_" + uuid.uuid4().hex[:12],
        "entry_type": PRIVATE_ENTRY,
        "backfilled": False,
        "spectator": None,
        "turn": 0,
        "history": [],
        "saved": False,
        "queue_wait_ms": None,       # プライベートは待機時間の意味が異なるため記録しない
        "deadline_ms": None,         # Wなし
        "prompt_version": None,
        "delay_model_version": None,
    }
    if mode == "human":
        asker, answerer = random.sample([host_sid, guest_sid], 2)
        room = {**base,
                "is_ai": False, "ground_truth": "human",
                "asker": asker, "answerer": answerer,
                "assignment_mode": "private_human"}
    else:  # shuffle: ゲストが判定者。回答者はホストかAIか。
        is_ai = random.random() < PRIVATE_SHUFFLE_AI_P
        room = {**base,
                "is_ai": is_ai,
                "ground_truth": "ai" if is_ai else "human",
                "asker": guest_sid,
                "answerer": None if is_ai else host_sid,
                "spectator": host_sid if is_ai else None,
                "assignment_mode": "private_shuffle"}
        if is_ai:
            # D8: AI戦なのでプロンプト/遅延モデルを固定して記録
            room["prompt_version"] = ai_backend.DEFAULT_PROMPT_VERSION
            room["delay_model_version"] = delay_model.DELAY_MODEL_VERSION
    _rooms[room_id] = room
    for sid in (host_sid, guest_sid):
        _sid_room[sid] = room_id
    return room_id


@socketio.on("create_private")
def _on_create_private(data):
    """
    ホストが1対1の部屋を作る。data: {password(合言葉), mode, consent_id}
    招待リンクを返し、ゲストが来るまで待機。
    """
    sid = request.sid
    password = ((data or {}).get("password") or "").strip()
    mode = (data or {}).get("mode", "human")
    cid = _check_consent(data)
    if not cid:
        return
    if not password:
        emit("private_error", {"msg": "合言葉を入力してください"})
        return
    if mode not in ("human", "shuffle"):
        emit("private_error", {"msg": "不正なモードです"})
        return
    pend = _new_pend_id()
    with _lock:
        _sid_consent[sid] = cid
        _pending_private[pend] = {"sid": sid, "mode": mode, "password": password,
                                  "created_at": _now_mono()}
        _emit_invite(pend, "private", mode)


@socketio.on("join_private")
def _on_join_private(data):
    """
    ゲストが招待リンクから入る。data: {token, password(合言葉), consent_id}
    1対1ならその場でゲーム開始、グループならロビーで待機。
    """
    sid = request.sid
    token = (data or {}).get("token") or ""
    password = ((data or {}).get("password") or "").strip()
    cid = _check_consent(data)
    if not cid:
        return
    with _lock:
        inv = _invite_lookup(token)
        if inv is None:
            emit("private_error",
                 {"msg": "この招待リンクは無効か、期限が切れています。"
                         "ホストに新しいリンクを発行してもらってください"})
            return
        pend = inv["pend"]
        tries = _pw_tries.get((sid, pend), 0)
        if tries >= JOIN_MAX_PW_TRIES:
            emit("private_error",
                 {"msg": "合言葉を間違えた回数が上限に達しました。ホストに確認してください"})
            return
        g = _pending_groups.get(pend)
        entry = g if g is not None else _pending_private.get(pend)
        if not hmac.compare_digest(password.encode("utf-8"),
                                   entry["password"].encode("utf-8")):
            _pw_tries[(sid, pend)] = tries + 1
            emit("private_error", {"msg": "合言葉が違います", "retry": True})
            return
        host_sid = g["host_sid"] if g is not None else entry["sid"]
        if sid == host_sid:
            emit("private_error", {"msg": "自分が作った部屋には参加できません"})
            return
        if g is not None:
            if sid in g["members"]:
                emit("private_error", {"msg": "すでに参加しています"})
                return
            if len(g["members"]) >= g["config"]["humans"]:
                emit("private_error", {"msg": "この部屋は満員です"})
                return
            _sid_consent[sid] = cid
            db.invite_used(_token_hash(token))
            g["members"].append(sid)
            full = len(g["members"]) >= g["config"]["humans"]
            _broadcast_lobby(pend)
            if full:
                _start_group(pend)
            return
        _sid_consent[sid] = cid
        db.invite_used(_token_hash(token))
        pending = _pending_private.pop(pend)
        room_id = _make_private_room(pending["sid"], sid, pending["mode"])
        room = _rooms[room_id]
        players = {room["asker"]: ASKER_KEY}
        if room["answerer"] is not None:
            players[room["answerer"]] = ANSWERER_KEY
        if room.get("spectator") is not None:
            players[room["spectator"]] = "p_spectator"
        _link_consents(room["game_id"], players, pending["sid"], pend)
    _notify_match(room_id)


@socketio.on("reissue_invite")
def _on_reissue_invite(data=None):
    """ホストが招待リンクを再発行する (古いリンクは無効)。開始前のみ。"""
    sid = request.sid
    with _lock:
        for pend, p in _pending_private.items():
            if p["sid"] == sid:
                _emit_invite(pend, "private", p["mode"])
                return
        for pend, g in _pending_groups.items():
            if g["host_sid"] == sid and not g["started"]:
                _emit_invite(pend, "group", g["config"]["game"])
                return
    emit("private_error", {"msg": "再発行できる部屋がありません"})


@socketio.on("cancel_private")
def _on_cancel_private(data=None):
    """ホストが待機をやめる。"""
    sid = request.sid
    with _lock:
        for key, pending in list(_pending_private.items()):
            if pending["sid"] == sid:
                _pending_private.pop(key, None)
        for key, g in list(_pending_groups.items()):
            if g["host_sid"] == sid:
                for m in g["members"]:
                    if m != sid:
                        socketio.emit("private_error",
                                      {"msg": "ホストが部屋を閉じました"}, to=m)
                _pending_groups.pop(key, None)
            elif sid in g["members"]:
                g["members"].remove(sid)
                _broadcast_lobby(key)


def _emit_spectate(room, kind, text):
    """観戦者(shuffleでAIに置き換えられたホスト)に会話を中継する。"""
    if room.get("spectator") is not None:
        socketio.emit("spect_message", {"kind": kind, "text": text},
                      to=room["spectator"])




#  グループ戦 (プライベート・合言葉制・インタビューパネル形式)
#
#  構造 (非対称型の大人数拡張。1対1を内包する):
#    - 判定者1人 (参加した人間からランダム選出)
#    - 回答者パネル = 残りの人間 + AI(ホスト設定数) + AIのふり役(人間から抽選)
#    - 判定者が質問 → パネル全員が匿名(プレイヤーA/B/C...)で回答 × MAX_TURNS
#    - 最後に判定者が全員を人間/AIにラベル付け。正答数がスコア
#    - 回答者の勝利条件: 人間=人間と見抜かれる / AIのふり役=AIと誤認させる
#
#  配役モード (roleplay=true):
#    全回答者(AI含む)に役柄カードを配布し、なりきって回答する遊びモード。
#    ※設計段階で「研究価値が薄い」として主線から除外された案のため、
#      entry_type='private_group' + games.prompt_version='rp-v1' で
#      研究データから分離できる形で実装している。
#
#  研究データ上の注意:
#    - クイックのグループ(ランダム構成マッチング)は次フェーズ。
#      N人同時キューの成立性とグループでのタイミング中立化は別設計問題。
#    - ホストが判定者に選ばれた場合、ホストは構成(AI数等)を知っているため
#      判定の難易度が下がる。games.result とは別に解析時に考慮すること。

GROUP_ENTRY = "private_group"
GROUP_MAX_HUMANS = 6
GROUP_MAX_AI = 3

# --- 変更2: 回答の表示方法 (パネル戦のみ。ホストがルーム作成時に選ぶ) ---
#   as_ready     … 書けた人から順に判定者へ表示 (従来。AIは遅延モデルで b1)
#   timed_reveal … 制限時間の終了時刻に全員分を一斉表示。全員が出し終えても待つ
#                  (AIの提出の速さが表示タイミングに漏れないようにするため)。
#                  このモードでは遅延モデルを使わない。
REVEAL_AS_READY = "as_ready"
REVEAL_TIMED = "timed_reveal"
REVEAL_CHAT = "chat_round"           # チャット戦 (ラウンド締切で公開。従来どおり)
TURN_TIME_LIMIT = 60                  # 一斉表示の制限時間(秒)の初期値
TURN_TIME_LIMIT_CHOICES_S = (30, 45, 60, 90, 120, 180)
# AIにも人間と同じ「（時間切れ）」を起こす確率。仮の値。
# 人間の実測の時間切れ率に合わせて更新すること (games.p_ai_timeout に記録される)。
P_AI_TIMEOUT = 0.05

# パネル戦の一斉表示まわりの状態遷移用 (質問・回答・締切タイマー・AIタスクが並行して触る)
_group_lock = threading.RLock()

PERSONA_CARDS = [
    "関西弁のおばちゃん", "中二病の高校生", "丁寧すぎる執事",
    "語尾が「にゃ」になる猫", "昭和の頑固親父", "ポエムを語りがちな詩人",
    "テンション高めのギャル", "言葉少なな忍者",
]

_pending_groups = {}  # 合言葉 -> {host_sid, config, members(sid一覧), started}


def _alias_name(i):
    return "プレイヤー" + chr(ord("A") + i)


def _group_room(room_id):
    room = _rooms.get(room_id)
    return room if room and room.get("group") else None


@socketio.on("create_group")
def _on_create_group(data):
    """
    ホストがグループ部屋を作る。config: key/humans/ai_count/human_as_ai/roleplay
    game='chat' ならチャット戦 (追加で rounds/deadline_s/char_limit/topic_source)。
    """
    sid = request.sid
    d = data or {}
    password = (d.get("password") or "").strip()
    cid = _check_consent(d)
    if not cid:
        return
    game = d.get("game", "panel")
    try:
        humans = int(d.get("humans", 2))
        ai_count = int(d.get("ai_count", 1))
        haa = int(d.get("human_as_ai", 0))
        level = int(d.get("level", 1))
        rounds = int(d.get("rounds", CHAT_ROUND_CHOICES[1]))
        deadline_s = int(d.get("deadline_s", CHAT_DEADLINE_CHOICES_S[1]))
        char_limit = int(d.get("char_limit", CHAT_CHAR_LIMIT_CHOICES[2]))
        turn_time_limit = int(d.get("turn_time_limit", TURN_TIME_LIMIT))
    except (TypeError, ValueError):
        emit("private_error", {"msg": "人数の指定が不正です"})
        return
    roleplay = bool(d.get("roleplay", False))
    topic_source = d.get("topic_source", "fixed")
    reveal_mode = d.get("reveal_mode", REVEAL_AS_READY)
    # 変更4: 回答者が他の回答者の過去ターンの回答を見られるか (パネル戦でホストが選ぶ)。
    # チャット戦は形式上全員の投稿が公開されるので常に見える
    answers_visible = (d.get("answers_visible") is True) if game == "panel" else True
    if game not in ("panel", "chat"):
        emit("private_error", {"msg": "不正なゲーム形式です"})
        return
    if game == "panel":
        if (reveal_mode not in (REVEAL_AS_READY, REVEAL_TIMED)
                or (reveal_mode == REVEAL_TIMED
                    and turn_time_limit not in TURN_TIME_LIMIT_CHOICES_S)):
            emit("private_error", {"msg": "表示方法の設定が不正です"})
            return
    else:
        reveal_mode = REVEAL_CHAT
    if game == "chat":
        roleplay = False  # 配役はパネル形式のみ
        if (rounds not in CHAT_ROUND_CHOICES
                or deadline_s not in CHAT_DEADLINE_CHOICES_S
                or char_limit not in CHAT_CHAR_LIMIT_CHOICES
                or topic_source not in ("fixed", "submitted")):
            emit("private_error", {"msg": "チャットの設定が不正です"})
            return
    if not password:
        emit("private_error", {"msg": "合言葉を入力してください"})
        return
    if not (2 <= humans <= GROUP_MAX_HUMANS):
        emit("private_error", {"msg": f"人間は2〜{GROUP_MAX_HUMANS}人です"})
        return
    if not (0 <= ai_count <= GROUP_MAX_AI):
        emit("private_error", {"msg": f"AIは0〜{GROUP_MAX_AI}体です"})
        return
    if not (1 <= level <= len(ai_backend.GROUP_LEVEL_VERSIONS)):
        emit("private_error", {"msg": "レベルの指定が不正です"})
        return
    # 回答者パネル = (humans - 判定者1) + ai_count は最低1必要
    if (humans - 1) + ai_count < 1:
        emit("private_error", {"msg": "回答者が0人になる設定です"})
        return
    if not (0 <= haa <= humans - 1):
        emit("private_error", {"msg": "AIのふり役が人間の回答者数を超えています"})
        return
    key = _new_pend_id()   # 部屋の内部ID (合言葉は部屋ごとの password。重複してよい)
    with _lock:
        _sid_consent[sid] = cid
        _pending_groups[key] = {
            "host_sid": sid, "members": [sid], "started": False,
            "password": password,
            "config": {"game": game, "humans": humans, "ai_count": ai_count,
                       "human_as_ai": haa, "roleplay": roleplay,
                       "level": level, "rounds": rounds,
                       "deadline_s": deadline_s, "char_limit": char_limit,
                       "topic_source": topic_source,
                       "reveal_mode": reveal_mode,
                       "answers_visible": answers_visible,
                       "turn_time_limit": (turn_time_limit
                                           if reveal_mode == REVEAL_TIMED
                                           else None)},
        }
        emit("group_lobby", {"key": key, "joined": 1, "needed": humans,
                             "is_host": True})
        _emit_invite(key, "group", game)


def _broadcast_lobby(key):
    g = _pending_groups.get(key)
    if not g:
        return
    for i, m in enumerate(g["members"]):
        socketio.emit("group_lobby",
                      {"key": key, "joined": len(g["members"]),
                       "needed": g["config"]["humans"],
                       "is_host": (m == g["host_sid"])},
                      to=m)


def _start_group(key):
    """人数が揃ったら(またはホスト開始で)ゲームを構成して開始する。"""
    g = _pending_groups.pop(key, None)
    if not g or g["started"]:
        return
    g["started"] = True
    if g["config"].get("game") == "chat":
        _start_chat(g, key)
        return
    cfg = g["config"]
    members = list(g["members"])

    judge = random.choice(members)
    human_answerers = [m for m in members if m != judge]
    # AIのふり役を人間回答者から抽選 (人数が足りなければ全員まで)
    haa_n = min(cfg["human_as_ai"], len(human_answerers))
    haa_set = set(random.sample(human_answerers, haa_n)) if haa_n else set()

    panel = []
    for m in human_answerers:
        panel.append({"sid": m,
                      "kind": "human_as_ai" if m in haa_set else "human",
                      "persona": None, "left": False})
    for _ in range(cfg["ai_count"]):
        panel.append({"sid": None, "kind": "ai", "persona": None,
                      "left": False})
    random.shuffle(panel)
    personas = random.sample(PERSONA_CARDS, len(panel)) \
        if cfg["roleplay"] else [None] * len(panel)
    for i, p in enumerate(panel):
        p["alias"] = _alias_name(i)
        p["persona"] = personas[i]

    room_id = "room_" + uuid.uuid4().hex[:8]
    has_ai = cfg["ai_count"] > 0
    timed = cfg["reveal_mode"] == REVEAL_TIMED
    _rooms[room_id] = {
        "game_id": "game_" + uuid.uuid4().hex[:12],
        "group": True,
        "entry_type": GROUP_ENTRY,
        "roleplay": cfg["roleplay"],
        "judge": judge,
        "host": g["host_sid"],
        "panel": panel,
        "turn": 0,
        "pending": set(),        # 今ターンで未回答のalias
        "current_q": None,       # {"text","compose_time_ms"}
        "log": [],               # 保存用の時系列ログ
        "saved": False,
        "prompt_version": (ai_backend.ROLEPLAY_PROMPT_VERSION
                           if cfg["roleplay"] else
                           ai_backend.GROUP_LEVEL_VERSIONS[cfg["level"] - 1]
                           ) if has_ai else None,
        # 一斉表示では遅延モデルを使わない
        "delay_model_version": (delay_model.DELAY_MODEL_VERSION
                                if has_ai and not timed else None),
        # 変更2: 表示方法。設定値はゲーム開始時に固定して記録する (D8)
        "reveal_mode": cfg["reveal_mode"],
        "turn_time_limit": cfg["turn_time_limit"],
        "p_ai_timeout": P_AI_TIMEOUT if timed and has_ai else None,
        "turn_answers": {},      # (一斉表示) 今ターンの提出 alias -> ログ項目
        "closed_turn": 0,        # (一斉表示) 締め切り済みの最終ターン
        # 変更4: 回答者に他の回答者の(締め切った)ターンの回答を見せるか
        "answers_visible": cfg["answers_visible"],
    }
    _sid_room[judge] = room_id
    for p in panel:
        if p["sid"] is not None:
            _sid_room[p["sid"]] = room_id
    players = {judge: "p_judge"}
    players.update({p["sid"]: "p_" + p["alias"] for p in panel
                    if p["sid"] is not None})
    _link_consents(_rooms[room_id]["game_id"], players, g["host_sid"], key)

    # 通知: 判定者にはパネルの匿名一覧、回答者には自分の役どころだけ
    reveal_info = {"reveal_mode": cfg["reveal_mode"],
                   "turn_time_limit": cfg["turn_time_limit"],
                   "answers_visible": cfg["answers_visible"]}
    socketio.emit("group_started",
                  {"role": "judge", "max_turns": MAX_TURNS,
                   "aliases": [p["alias"] for p in panel], **reveal_info},
                  to=judge)
    for p in panel:
        if p["sid"] is None:
            continue
        socketio.emit("group_started",
                      {"role": "answerer", "max_turns": MAX_TURNS,
                       "alias": p["alias"],
                       "act_as_ai": p["kind"] == "human_as_ai",
                       "persona": p["persona"], **reveal_info},
                      to=p["sid"])


@socketio.on("start_group")
def _on_start_group(data):
    """ホストが手動開始する (2人以上集まっていれば人数未満でも開始可)。"""
    sid = request.sid
    key = ((data or {}).get("key") or "").strip()
    with _lock:
        g = _pending_groups.get(key)
        if not g or g["host_sid"] != sid:
            return
        if len(g["members"]) < 2:
            socketio.emit("private_error",
                          {"msg": "開始には2人以上必要です"}, to=sid)
            return
        # 実際に集まった人数で構成し直す
        g["config"]["humans"] = len(g["members"])
        g["config"]["human_as_ai"] = min(g["config"]["human_as_ai"],
                                         len(g["members"]) - 1)
    _start_group(key)


def _group_ai_task(room_id, panel_index, turn):
    """
    グループ戦のAIパネリスト1体ぶんの回答生成。
      as_ready     … b1遅延を入れてから判定者へ
      timed_reveal … 遅延なしで提出しておく (表示は締切時に一斉)。
                     確率 p_ai_timeout で「（時間切れ）」にする。抽選はAPIを呼ぶ前に行い、
                     当たったら呼ばない (結果は同じで、呼び出しが無駄にならない)
    """
    room = _group_room(room_id)
    if not room:
        return
    p = room["panel"][panel_index]
    timed = room["reveal_mode"] == REVEAL_TIMED
    if timed and random.random() < room["p_ai_timeout"]:
        _group_submit_timed(room_id, turn, p["alias"], None, None, forced=True)
        return
    # 質問と「このAI自身の」過去回答を交互に並べる。
    # 質問だけを積むと未回答に見えて過去の質問にまでまとめて答えてしまうため、
    # 各質問に自分の回答を対にして渡す。他のパネリストの回答はこのAIには
    # 見えていない前提なので含めない。
    # 自分が時間切れだったターンは、質問ごと渡さない
    # (「（時間切れ）」を自分の発言として学ばせないため)。
    skip = {e["turn"] for e in room["log"]
            if e["kind"] == "answer" and e["alias"] == p["alias"]
            and e.get("timed_out")}
    history = []
    for e in room["log"]:
        if e["turn"] in skip:
            continue
        if e["kind"] == "question":
            history.append({"role": "questioner", "text": e["text"]})
        elif e["kind"] == "answer" and e["alias"] == p["alias"]:
            history.append({"role": "ai", "text": e["text"]})
    reply, gen_err = _ai_reply(history, room["prompt_version"],
                               persona=p["persona"])
    if timed:
        _group_submit_timed(room_id, turn, p["alias"], reply, None,
                            generation_error=gen_err)
        return
    delay_s = _reply_delay_s(reply, gen_err)
    socketio.sleep(delay_s)
    room = _group_room(room_id)
    if not room:
        return
    _group_receive_answer(room_id, p["alias"], reply,
                          compose_time_ms=None,
                          displayed_delay_ms=int(delay_s * 1000),
                          generation_error=gen_err)


def _group_receive_answer(room_id, alias, text,
                          compose_time_ms, displayed_delay_ms,
                          generation_error=None):
    """人間/AI共通の回答受付。判定者へ中継し、全員揃ったらターンを締める。"""
    room = _group_room(room_id)
    if not room or alias not in room["pending"]:
        return
    room["pending"].discard(alias)
    room["log"].append({"kind": "answer", "turn": room["turn"],
                        "alias": alias, "text": text,
                        "compose_time_ms": compose_time_ms,
                        "displayed_delay_ms": displayed_delay_ms,
                        "generation_error": generation_error})
    active = [p for p in room["panel"]
              if not p["left"] or p["sid"] is None]
    socketio.emit("group_answer",
                  {"alias": alias, "text": text, "turn": room["turn"],
                   "answered": len(active) - len(room["pending"]),
                   "panel_size": len(active)},
                  to=room["judge"])
    if not room["pending"]:
        can_judge = room["turn"] >= MAX_TURNS
        socketio.emit("group_turn_complete",
                      {"turn": room["turn"], "max_turns": MAX_TURNS,
                       "can_judge": can_judge},
                      to=room["judge"])
        _group_share_answers(room, room["turn"])


def _group_share_answers(room, turn):
    """
    変更4: ターンが締まった後に、回答者へ「他の回答者の」そのターンの回答を送る。
    answers_visible が偽なら何も送らない (回答者に他人の回答が届く経路はこれだけ)。
    自分の回答は含めない。締まる前のターンの回答は決して送らない。
    """
    if not room.get("answers_visible"):
        return
    answers = [{"alias": e["alias"], "text": e["text"]} for e in room["log"]
               if e["kind"] == "answer" and e["turn"] == turn]
    for p in room["panel"]:
        if p["sid"] is None or p["left"]:
            continue
        others = [a for a in answers if a["alias"] != p["alias"]]
        socketio.emit("group_peer_answers", {"turn": turn, "answers": others},
                      to=p["sid"])


def _group_submit_timed(room_id, turn, alias, text, compose_time_ms,
                        generation_error=None, forced=False):
    """
    (一斉表示) 回答を締切まで預かる。判定者には何も送らない
    (途中の「何人回答済み」も、AIの速さが漏れるので出さない)。
    締切後・別ターン・提出済みなら受け付けず False。
    """
    with _group_lock:
        room = _group_room(room_id)
        if (not room or room["turn"] != turn or room["closed_turn"] >= turn
                or alias not in room["pending"]):
            return False
        room["pending"].discard(alias)
        timed_out = forced or generation_error == ai_backend.GEN_SAFETY_BLOCK
        room["turn_answers"][alias] = {
            "kind": "answer", "turn": turn, "alias": alias,
            "text": TIMEOUT_TEXT if timed_out else text,
            "compose_time_ms": compose_time_ms,
            "displayed_delay_ms": None,      # 一斉表示では遅延を挿入しない
            "generation_error": generation_error,
            "timed_out": 1 if timed_out else 0,
            "timeout_forced": 1 if forced else 0,
        }
        return True


def _group_timer(room_id, turn, wait_s):
    socketio.sleep(wait_s)
    _group_close_turn(room_id, turn)


def _group_close_turn(room_id, turn):
    """
    (一斉表示) 制限時間の終了時刻に全員分を一斉に判定者へ出す。
    全員が出し終えていても、この時刻までは出さない。未提出は「（時間切れ）」。
    書きかけの文面は扱わない (パネル戦には下書きの仕組みがない)。
    """
    with _group_lock:
        room = _group_room(room_id)
        if not room or room["turn"] != turn or room["closed_turn"] >= turn:
            return
        room["closed_turn"] = turn
        out = []
        for p in room["panel"]:
            if p["left"] and p["sid"] is not None:
                continue
            e = room["turn_answers"].get(p["alias"]) or {
                "kind": "answer", "turn": turn, "alias": p["alias"],
                "text": TIMEOUT_TEXT, "compose_time_ms": None,
                "displayed_delay_ms": None, "generation_error": None,
                "timed_out": 1, "timeout_forced": 0}
            room["log"].append(e)
            out.append({"alias": p["alias"], "text": e["text"]})
            if p["sid"] is not None:
                socketio.emit("group_turn_closed",
                              {"turn": turn, "timed_out": bool(e["timed_out"])},
                              to=p["sid"])
        room["pending"] = set()
        room["turn_answers"] = {}
        can_judge = turn >= MAX_TURNS
        socketio.emit("group_reveal",
                      {"turn": turn, "answers": out, "max_turns": MAX_TURNS,
                       "can_judge": can_judge},
                      to=room["judge"])
        socketio.emit("group_turn_complete",
                      {"turn": turn, "max_turns": MAX_TURNS,
                       "can_judge": can_judge},
                      to=room["judge"])
        _group_share_answers(room, turn)


@socketio.on("submit_group_question")
def _on_group_question(data):
    """判定者の質問。人間回答者へ配信し、AI回答タスクを起動する。"""
    sid = request.sid
    room_id = _sid_room.get(sid)
    room = _group_room(room_id)
    if not room or sid != room["judge"]:
        return
    timed = room["reveal_mode"] == REVEAL_TIMED
    with _group_lock:
        if room["pending"] or room["turn"] >= MAX_TURNS:
            return  # 前ターン未完 or 上限
        if timed and room["closed_turn"] < room["turn"]:
            return  # 一斉表示: 締切前は全員回答済みでも次へ進めない
        text = ((data or {}).get("text") or "").strip()
        if not text:
            return
        rej = _screen_input(room["game_id"], room["turn"] + 1, text,
                            "question", identity_check=True)
        if rej:
            _emit_rejection(rej)
            return
        room["turn"] += 1
        turn = room["turn"]
        room["log"].append({"kind": "question", "turn": turn,
                            "alias": None, "text": text,
                            "compose_time_ms": (data or {}).get("compose_time_ms"),
                            "displayed_delay_ms": None})
        room["pending"] = {p["alias"] for p in room["panel"] if not p["left"]}
        room["turn_answers"] = {}
    q_payload = {"text": text, "turn": turn, "max_turns": MAX_TURNS}
    if timed:
        limit = room["turn_time_limit"]
        q_payload["deadline_ms"] = limit * 1000
        # 締切タイマーは質問を受け付けた時点から (判定者・回答者に同じ残り時間を見せる)
        socketio.start_background_task(_group_timer, room_id, turn, limit)
        socketio.emit("group_question_sent",
                      {"turn": turn, "deadline_ms": limit * 1000},
                      to=room["judge"])
    for i, p in enumerate(room["panel"]):
        if p["left"]:
            continue
        if p["sid"] is None:
            socketio.start_background_task(_group_ai_task, room_id, i, turn)
        else:
            socketio.emit("group_question", q_payload, to=p["sid"])


@socketio.on("submit_group_answer")
def _on_group_answer(data):
    """(人間の回答者) 自分のaliasで回答する。"""
    sid = request.sid
    room_id = _sid_room.get(sid)
    room = _group_room(room_id)
    if not room:
        return
    me = next((p for p in room["panel"] if p["sid"] == sid), None)
    if me is None:
        return
    timed = room["reveal_mode"] == REVEAL_TIMED
    if timed and room["turn"] >= 1 and room["closed_turn"] >= room["turn"]:
        # 締切後に届いた回答は受け付けない (表示もしない)
        emit("group_answer_late", {"msg": "時間切れでした。この回答は送信されませんでした。"})
        return
    if me["alias"] not in room["pending"]:
        return
    text = ((data or {}).get("text") or "").strip()
    if not text:
        return
    rej = _screen_input(room["game_id"], room["turn"], text,
                        "answer", identity_check=False)
    if rej:
        _emit_rejection(rej)
        return
    if timed:
        ok = _group_submit_timed(room_id, room["turn"], me["alias"], text,
                                 (data or {}).get("compose_time_ms"))
        if ok:
            emit("group_answer_accepted", {"turn": room["turn"]})
        else:
            emit("group_answer_late",
                 {"msg": "時間切れでした。この回答は送信されませんでした。"})
        return
    _group_receive_answer(room_id, me["alias"], text,
                          compose_time_ms=(data or {}).get("compose_time_ms"),
                          displayed_delay_ms=None)


def _save_group_game(room, labels, n_correct, n_total):
    if room.get("saved"):
        return
    game_id = room["game_id"]
    ai_n = sum(1 for p in room["panel"] if p["kind"] == "ai")
    excluded, excl_reason = _exclusion(room["log"])
    db.save_game(
        ng_dict_hash=NG.hash,
        analysis_excluded=excluded, exclusion_reason=excl_reason,
        game_id=game_id, entry_type=GROUP_ENTRY,
        player_count=1 + len(room["panel"]),
        ai_present=ai_n > 0, ai_count=ai_n,
        ai_model=ai_backend.MODEL_NAME if ai_n else None,
        result=f"{n_correct}/{n_total}",
        ground_truth_identity=None,   # グループは1対1のground_truthを持たない
        backfilled=False,
        queue_wait_ms=None, ai_switch_deadline_ms=None,
        prompt_version=room["prompt_version"],
        delay_model_version=room["delay_model_version"],
        assignment_mode="private_group",
        reveal_mode=room["reveal_mode"],
        turn_time_limit=room["turn_time_limit"],
        p_ai_timeout=room["p_ai_timeout"],
        answers_visible=room["answers_visible"],   # 変更4: ホストの選択
    )
    db.save_player(game_id, "p_judge", role="human",
                   vote_target=None, correct=None, alias="判定者")
    for p in room["panel"]:
        label = labels.get(p["alias"])
        truth_is_ai = (p["kind"] == "ai")
        correct = (None if label is None
                   else (label == "ai") == truth_is_ai)
        db.save_player(game_id, "p_" + p["alias"], role=p["kind"],
                       vote_target=None, correct=correct,
                       judged_as=label, persona=p["persona"],
                       alias=p["alias"])
    # メッセージ: 質問→そのターンの各回答(reply_to=質問id)
    qid_by_turn = {}
    for e in room["log"]:
        if e["kind"] == "question":
            qid_by_turn[e["turn"]] = db.save_message(
                game_id, e["turn"], "p_judge", "question", e["text"],
                compose_time_ms=e["compose_time_ms"])
        else:
            db.save_message(
                game_id, e["turn"], "p_" + e["alias"], "answer",
                e["text"], reply_to=qid_by_turn.get(e["turn"]),
                compose_time_ms=e["compose_time_ms"],
                displayed_delay_ms=e["displayed_delay_ms"],
                generation_error=e.get("generation_error"),
                timed_out=e.get("timed_out"),
                timeout_forced=e.get("timeout_forced"))
    room["saved"] = True


@socketio.on("submit_group_judgement")
def _on_group_judgement(data):
    """判定者の最終ラベル付け {labels: {alias: 'ai'|'human'}} を受け取る。"""
    sid = request.sid
    room_id = _sid_room.get(sid)
    room = _group_room(room_id)
    if not room or sid != room["judge"]:
        return
    if room["turn"] < 1:
        return
    if (room["reveal_mode"] == REVEAL_TIMED
            and room["closed_turn"] < room["turn"]):
        return  # 一斉表示: 最後のターンの締切前は判定できない
    labels = (data or {}).get("labels") or {}
    reveal = []
    n_correct = 0
    n_total = 0
    for p in room["panel"]:
        label = labels.get(p["alias"])
        truth_is_ai = (p["kind"] == "ai")
        ok = (label == "ai") == truth_is_ai if label else None
        if ok is not None:
            n_total += 1
            n_correct += int(ok)
        reveal.append({"alias": p["alias"],
                       "truth": "ai" if truth_is_ai else "human",
                       "was_acting": p["kind"] == "human_as_ai",
                       "judged_as": label, "correct": ok,
                       "persona": p["persona"]})
    _save_group_game(room, labels, n_correct, n_total)

    socketio.emit("group_result",
                  {"you_are": "judge", "score": n_correct,
                   "total": n_total, "reveal": reveal,
                   "game_id": room["game_id"]},
                  to=room["judge"])
    for p in room["panel"]:
        if p["sid"] is None:
            continue
        label = labels.get(p["alias"])
        if p["kind"] == "human_as_ai":
            won = (label == "ai")     # AIと誤認させたら勝ち
        else:
            won = (label == "human")  # 人間と見抜かれたら勝ち
        socketio.emit("group_result",
                      {"you_are": "answerer", "alias": p["alias"],
                       "your_kind": p["kind"], "judged_as": label,
                       "you_won": won, "reveal": reveal,
                       "game_id": room["game_id"]},
                      to=p["sid"])
    # 部屋の後始末
    _sid_room.pop(room["judge"], None)
    for p in room["panel"]:
        if p["sid"] is not None:
            _sid_room.pop(p["sid"], None)
    _rooms.pop(room_id, None)


#  チャット戦 (プライベート・合言葉制・お題チャット形式)
#
#  構造:
#    - 参加者 = 人間全員 + AI(ホスト設定数)。全員が匿名(プレイヤーA/B/C...)
#    - お題が出る → 制限時間後に全員の投稿を一斉公開、をホスト指定ラウンド数
#      (公開が一斉なので、返信の速さが判別の手がかりにならない = 遅延モデル不要)
#    - 続けて「誰が怪しいか」を同じ形式で CHAT_DISCUSS_ROUNDS 回
#    - 最後に人間全員が、自分以外の全員を人間/AIにラベル付け
#    - 勝利条件: 人間=過半数に人間と判定される / AIのふり役=過半数にAIと判定される
#
#  お題: 固定リストから出す / 開始前に全員が案を出し、そこから抽選
#        (案が足りなければ固定リストで補う)
#  締切時に投稿していない人は、入力欄に残っていた文(下書き)を自動投稿する。
#  AIへの入力:
#    - 雑談ラウンド: お題と自分の過去の投稿だけ (他の人の投稿は見せない)
#    - 詰めラウンド: 全員のこれまでの投稿一覧を見せる
#  AIの長さ: 過去の人間の発言の打鍵速度(文字/秒の中央値) × 制限時間 を上限にする
#            (文字上限でも頭打ち)。根拠は games.game_config に記録する。
#
#  研究データ上の注意:
#    - entry_type='private_chat'。判定票は votes テーブル (判定者が複数いるため)
#    - 投稿は messages.kind = post / post_auto(締切時の下書き) / post_empty
#    - 詰めラウンドの投稿は他の参加者の判定に影響し合うため、判定は独立ではない

CHAT_ENTRY = "private_chat"
CHAT_ROUND_CHOICES = (3, 4, 5)
CHAT_DEADLINE_CHOICES_S = (30, 45, 60, 90, 120, 180)
CHAT_CHAR_LIMIT_CHOICES = (40, 60, 100, 140)
CHAT_DISCUSS_ROUNDS = 2
CHAT_PROPOSAL_S = 60         # お題案の募集時間
CHAT_TOPIC_MAX = 40          # お題案の文字数上限
CHAT_CLOSE_GRACE_S = 1.5     # 締切後、最後の下書きが届くのを待つ猶予
CHAT_REVEAL_PAUSE_S = 4.0    # 公開から次のお題までの間 (読む時間)
CHAT_AI_WAIT_MAX_S = 20.0    # 締切時にAIの生成が終わっていない場合に待つ上限
CHAT_MIN_CPS_SAMPLES = 20    # 打鍵速度をDBから出すのに必要な最低件数

CHAT_FIXED_TOPICS = [
    "最近ハマってること", "休みの日の過ごし方", "子どもの頃の夢",
    "コンビニでつい買うもの", "最近ちょっとイラッとしたこと", "好きな季節とその理由",
    "朝ごはんは食べる派？抜く派？", "今いちばん行きたい場所", "最近見た夢",
    "地味に自慢できること", "人生最後に食べたいもの", "最近買ってよかったもの",
    "苦手な食べ物", "1万円もらったら何に使う？", "最近笑ったこと",
    "雨の日の過ごし方", "犬派？猫派？", "いちばん古い記憶",
    "寝る前にやってること", "最近の小さな失敗",
]
CHAT_DISCUSS_TOPICS = [
    "この中でAIっぽいのは誰？ 理由も一言で",
    "ここまでの話を踏まえて、最後に一言（疑ってる人・信じてる人など）",
]

# チャット戦の状態遷移用。ハンドラ・タイマー・AIタスクが並行して触るため。
# (_start_group が _lock 内から呼ばれるので、_lock とは別のロックにする)
_chat_lock = threading.RLock()


def _chat_room(room_id):
    room = _rooms.get(room_id)
    return room if room and room.get("chat") else None


def _chat_humans(room):
    return [p for p in room["people"] if p["sid"] is not None and not p["left"]]


def _chat_me(room, sid):
    return next((p for p in room["people"] if p["sid"] == sid), None)


def _chat_pause_s():
    return 0.1 if os.environ.get("GAME_FAST_DELAY") == "1" else CHAT_REVEAL_PAUSE_S


def _human_cps():
    """
    過去の人間の発言から打鍵速度(文字/秒)の中央値を求める。
    compose_time_ms は人間の発言にしか入らない。外れ値(放置など)に強いよう中央値。
    件数が足りなければ遅延モデルの暫定値を使う。返り値: (cps, 根拠の説明)
    """
    with db._conn() as conn:
        rows = conn.execute(
            "SELECT char_count, compose_time_ms FROM messages "
            "WHERE compose_time_ms > 0 AND char_count > 0").fetchall()
    rates = sorted(r[0] * 1000.0 / r[1] for r in rows)
    if len(rates) < CHAT_MIN_CPS_SAMPLES:
        p = delay_model.PARAMS
        return (p["cps_min"] + p["cps_max"]) / 2, "placeholder"
    return rates[len(rates) // 2], f"db_median_n{len(rates)}"


def _start_chat(g, pend=None):
    """ロビーが揃ったらチャット戦を構成して開始する (_start_group から呼ばれる)。"""
    cfg = dict(g["config"])
    members = list(g["members"])
    haa_n = min(cfg["human_as_ai"], len(members) - 1)
    haa_set = set(random.sample(members, haa_n)) if haa_n else set()
    people = [{"sid": m, "kind": "human_as_ai" if m in haa_set else "human",
               "left": False} for m in members]
    people += [{"sid": None, "kind": "ai", "left": False}
               for _ in range(cfg["ai_count"])]
    random.shuffle(people)
    for i, p in enumerate(people):
        p["alias"] = _alias_name(i)

    has_ai = cfg["ai_count"] > 0
    cps, cps_source = _human_cps()
    cfg.update(cps=round(cps, 3), cps_source=cps_source,
               ai_char_cap=max(10, min(cfg["char_limit"],
                                       int(cps * cfg["deadline_s"]))),
               discuss_rounds=CHAT_DISCUSS_ROUNDS)
    room_id = "room_" + uuid.uuid4().hex[:8]
    _rooms[room_id] = {
        "game_id": "game_" + uuid.uuid4().hex[:12],
        "chat": True,
        "entry_type": CHAT_ENTRY,
        "host": g["host_sid"],
        "people": people,
        "config": cfg,
        "phase": None,           # proposal / talk / discuss / reveal / vote
        "round": 0,
        "topic": None,
        "topics": [],
        "proposals": {},         # alias -> お題案
        "posts": {},             # 今ラウンドの投稿 alias -> {text, compose_time_ms}
        "drafts": {},            # 今ラウンドの下書き alias -> text
        "ng_drafts": {},         # 今ラウンドでNGに当たった最後の下書き alias -> text
        "closed_round": 0,
        "votes": {},             # alias -> {対象alias: 'ai'|'human'}
        "log": [],
        "saved": False,
        "prompt_version": (ai_backend.GROUP_LEVEL_VERSIONS[cfg["level"] - 1]
                           if has_ai else None),
    }
    for p in people:
        if p["sid"] is not None:
            _sid_room[p["sid"]] = room_id
    _link_consents(_rooms[room_id]["game_id"],
                   {p["sid"]: "p_" + p["alias"] for p in people
                    if p["sid"] is not None},
                   g["host_sid"], pend)

    aliases = [p["alias"] for p in people]
    for p in people:
        if p["sid"] is None:
            continue
        socketio.emit("chat_started",
                      {"alias": p["alias"], "aliases": aliases,
                       "act_as_ai": p["kind"] == "human_as_ai",
                       "rounds": cfg["rounds"],
                       "discuss_rounds": CHAT_DISCUSS_ROUNDS,
                       "deadline_s": cfg["deadline_s"],
                       "char_limit": cfg["char_limit"],
                       "topic_source": cfg["topic_source"]},
                      to=p["sid"])
    with _chat_lock:
        if cfg["topic_source"] == "submitted":
            _chat_begin_proposals(room_id)
        else:
            _rooms[room_id]["topics"] = random.sample(CHAT_FIXED_TOPICS,
                                                      cfg["rounds"])
            _chat_begin_round(room_id, 1)


def _chat_timer(room_id, wait_s, fn, *args):
    """wait_s 秒後に fn(room_id, *args) を呼ぶ。状態の確認は fn 側で行う。"""
    socketio.sleep(wait_s)
    if _chat_room(room_id):
        fn(room_id, *args)


def _chat_begin_proposals(room_id):
    room = _chat_room(room_id)
    room["phase"] = "proposal"
    for p in _chat_humans(room):
        socketio.emit("chat_proposal",
                      {"deadline_ms": CHAT_PROPOSAL_S * 1000,
                       "max_len": CHAT_TOPIC_MAX},
                      to=p["sid"])
    socketio.start_background_task(_chat_timer, room_id, CHAT_PROPOSAL_S,
                                   _chat_end_proposals)


def _chat_end_proposals(room_id):
    """お題案を締め切り、ラウンド数ぶんのお題を決める (足りなければ固定リストで補う)。"""
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["phase"] != "proposal":
            return
        n = room["config"]["rounds"]
        for alias, text in room["proposals"].items():
            room["log"].append({"kind": "topic_proposal", "round": 0,
                                "alias": alias, "text": text,
                                "compose_time_ms": None})
        props = list(dict.fromkeys(room["proposals"].values()))  # 重複を除く
        picked = random.sample(props, min(n, len(props)))
        rest = [t for t in CHAT_FIXED_TOPICS if t not in picked]
        topics = picked + random.sample(rest, n - len(picked))
        random.shuffle(topics)
        room["topics"] = topics
        _chat_begin_round(room_id, 1)


def _chat_begin_round(room_id, r):
    room = _chat_room(room_id)
    cfg = room["config"]
    talk = r <= cfg["rounds"]
    topic = (room["topics"][r - 1] if talk
             else CHAT_DISCUSS_TOPICS[r - cfg["rounds"] - 1])
    room.update(phase="talk" if talk else "discuss", round=r, topic=topic,
                posts={}, drafts={}, ng_drafts={})
    room["log"].append({"kind": "topic" if talk else "discuss_topic",
                        "round": r, "alias": None, "text": topic,
                        "compose_time_ms": None})
    for p in _chat_humans(room):
        socketio.emit("chat_round",
                      {"round": r, "total": cfg["rounds"] + CHAT_DISCUSS_ROUNDS,
                       "phase": room["phase"], "topic": topic,
                       "deadline_ms": cfg["deadline_s"] * 1000,
                       "char_limit": cfg["char_limit"]},
                      to=p["sid"])
    for i, p in enumerate(room["people"]):
        if p["sid"] is None:
            socketio.start_background_task(_chat_ai_task, room_id, i, r)
    socketio.start_background_task(
        _chat_timer, room_id, cfg["deadline_s"] + CHAT_CLOSE_GRACE_S,
        _chat_close_round, r)


def _chat_ai_history(room, alias):
    """AI1体ぶんの入力。雑談中はお題と自分の投稿のみ、詰めでは全員の投稿一覧を渡す。"""
    note = ("(参加者全員が同じお題に同時に投稿するグループチャット。"
            f"{room['config']['ai_char_cap']}字以内で投稿)")
    own = {e["round"]: e["text"] for e in room["log"]
           if e["alias"] == alias and e["kind"].startswith("post") and e["text"]}
    history = []
    for e in room["log"]:
        if e["kind"] == "topic" and e["round"] in own:
            history.append({"role": "questioner",
                            "text": f"【お題】{e['text']}\n{note}"})
            history.append({"role": "ai", "text": own[e["round"]]})
    if room["phase"] == "talk":
        history.append({"role": "questioner",
                        "text": f"【お題】{room['topic']}\n{note}"})
        return history
    lines = [f"あなたは{alias}。これまでの全員の投稿:"]
    for e in room["log"]:
        if e["kind"] in ("topic", "discuss_topic") and e["round"] < room["round"]:
            lines.append(f"\n[お題] {e['text']}")
        elif e["kind"].startswith("post"):
            lines.append(f"{e['alias']}: {e['text'] or '(未投稿)'}")
    lines.append(f"\n【お題】{room['topic']}\n{note}")
    history.append({"role": "questioner", "text": "\n".join(lines)})
    return history


def _chat_ai_task(room_id, panel_index, r):
    """AI1体ぶんの投稿を生成する。公開は締切時に一斉なので遅延は入れない。"""
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["round"] != r:
            return
        p = room["people"][panel_index]
        history = _chat_ai_history(room, p["alias"])
        prompt_version = room["prompt_version"]
        limit = room["config"]["char_limit"]
    reply, gen_err = ai_backend.generate_reply_result(
        history, prompt_version=prompt_version)
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["round"] != r or room["phase"] not in ("talk", "discuss"):
            return
        # セーフティブロックは本文を見せない (締切時に「未投稿」と同じ扱いで公開)
        room["posts"][p["alias"]] = {"text": reply[:limit],
                                     "compose_time_ms": None,
                                     "generation_error": gen_err}
        _chat_close_if_all_posted(room_id)


def _chat_close_if_all_posted(room_id):
    """全員が投稿済みなら締切を待たずに公開する (誰が先に出したかは漏れない)。"""
    room = _chat_room(room_id)
    if all(p["alias"] in room["posts"] for p in room["people"] if not p["left"]):
        socketio.start_background_task(_chat_close_round, room_id, room["round"])


def _chat_close_round(room_id, r):
    """ラウンドを締め切り、全員の投稿を一斉に公開する。"""
    # AIの生成が終わっていなければ少し待つ (ロックの外で)
    waited = 0.0
    while waited < CHAT_AI_WAIT_MAX_S:
        room = _chat_room(room_id)
        if not room or room["round"] != r:
            return
        if all(p["alias"] in room["posts"]
               for p in room["people"] if p["sid"] is None):
            break
        socketio.sleep(0.5)
        waited += 0.5
    with _chat_lock:
        room = _chat_room(room_id)
        if (not room or room["round"] != r or room["closed_round"] >= r
                or room["phase"] not in ("talk", "discuss")):
            return
        room["closed_round"] = r
        room["phase"] = "reveal"
        # NGに当たった下書きは「こういう文が考えられていた」記録として、
        # 1人1ラウンドにつき最後の1件だけ残す (公開も自動投稿もしない)
        for a, t in room["ng_drafts"].items():
            db.save_blocked_input(room["game_id"], r, t, NG.hash,
                                  db.BLOCK_NG_DRAFT, "draft", NG.match(t))
        out = []
        for p in room["people"]:
            if p["left"]:
                continue
            a = p["alias"]
            gen_err = None
            if a in room["posts"]:
                kind = "post"
                text = room["posts"][a]["text"]
                ct = room["posts"][a]["compose_time_ms"]
                gen_err = room["posts"][a].get("generation_error")
                if gen_err == ai_backend.GEN_SAFETY_BLOCK:
                    kind, text = "post_empty", ""
            elif room["drafts"].get(a):
                kind, text, ct = "post_auto", room["drafts"][a], None
            else:
                kind, text, ct = "post_empty", "", None
            room["log"].append({"kind": kind, "round": r, "alias": a,
                                "text": text, "compose_time_ms": ct,
                                "generation_error": gen_err})
            out.append({"alias": a, "text": text})
        for p in _chat_humans(room):
            socketio.emit("chat_reveal", {"round": r, "posts": out}, to=p["sid"])
    socketio.sleep(_chat_pause_s())
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["phase"] != "reveal" or room["round"] != r:
            return
        if r < room["config"]["rounds"] + CHAT_DISCUSS_ROUNDS:
            _chat_begin_round(room_id, r + 1)
        else:
            _chat_begin_vote(room_id)


def _chat_vote_targets(room, alias):
    return [p["alias"] for p in room["people"]
            if not p["left"] and p["alias"] != alias]


def _chat_begin_vote(room_id):
    room = _chat_room(room_id)
    room["phase"] = "vote"
    for p in _chat_humans(room):
        socketio.emit("chat_vote",
                      {"aliases": _chat_vote_targets(room, p["alias"])},
                      to=p["sid"])


@socketio.on("chat_propose")
def _on_chat_propose(data):
    """お題案を1つ受け付ける (再送で上書き)。全員出したら締め切る。"""
    sid = request.sid
    room_id = _sid_room.get(sid)
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["phase"] != "proposal":
            return
        me = _chat_me(room, sid)
        text = ((data or {}).get("text") or "").strip()[:CHAT_TOPIC_MAX]
        if not me or not text:
            return
        rej = _screen_input(room["game_id"], 0, text, "proposal",
                            identity_check=True)
        if rej:
            msg = ("正体(AI/人間)に関わるお題は使えません。書き直してください"
                   if rej["kind"] == "identity" else rej["msg"])
            emit("chat_propose_result",
                 {"ok": False, "msg": msg, "restore": rej["restore"]})
            return
        room["proposals"][me["alias"]] = text
        emit("chat_propose_result", {"ok": True})
        if all(p["alias"] in room["proposals"] for p in _chat_humans(room)):
            _chat_end_proposals(room_id)


@socketio.on("chat_draft")
def _on_chat_draft(data):
    """入力中の文を受け取っておく。締切までに投稿されなければこれを自動投稿する。"""
    sid = request.sid
    with _chat_lock:
        room = _chat_room(_sid_room.get(sid))
        if not room or room["phase"] not in ("talk", "discuss"):
            return
        me = _chat_me(room, sid)
        if not me or me["alias"] in room["posts"]:
            return
        text = ((data or {}).get("text") or "").strip()[:room["config"]["char_limit"]]
        if text and NG.match(text):
            # NGの下書きは自動投稿させない。記録は締切時に最後の1件だけ (件数を膨らませない)
            room["ng_drafts"][me["alias"]] = text
            text = ""
        room["drafts"][me["alias"]] = text


@socketio.on("chat_post")
def _on_chat_post(data):
    """今ラウンドの投稿 (1ラウンド1回)。公開は締切時に一斉。"""
    sid = request.sid
    room_id = _sid_room.get(sid)
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["phase"] not in ("talk", "discuss"):
            return
        me = _chat_me(room, sid)
        if not me or me["alias"] in room["posts"]:
            return
        text = ((data or {}).get("text") or "").strip()
        if not text:
            return
        rej = _screen_input(room["game_id"], room["round"], text, "post",
                            identity_check=False)
        if rej:
            _emit_rejection(rej)
            return
        room["posts"][me["alias"]] = {
            "text": text[:room["config"]["char_limit"]],
            "compose_time_ms": (data or {}).get("compose_time_ms")}
        emit("chat_posted", {"round": room["round"]})
        _chat_close_if_all_posted(room_id)


@socketio.on("chat_vote")
def _on_chat_vote(data):
    """最終判定 {labels: {alias: 'ai'|'human'}}。自分以外の全員ぶん必要。"""
    sid = request.sid
    room_id = _sid_room.get(sid)
    with _chat_lock:
        room = _chat_room(room_id)
        if not room or room["phase"] != "vote":
            return
        me = _chat_me(room, sid)
        labels = (data or {}).get("labels") or {}
        targets = _chat_vote_targets(room, me["alias"]) if me else []
        if not me or any(labels.get(a) not in ("ai", "human") for a in targets):
            return
        room["votes"][me["alias"]] = {a: labels[a] for a in targets}
        if all(p["alias"] in room["votes"] for p in _chat_humans(room)):
            _chat_finish(room_id)


def _chat_finish(room_id):
    """全員の判定が揃ったら集計・保存し、各自に結果を送る。"""
    room = _chat_room(room_id)
    votes = room["votes"]
    ai_votes = {p["alias"]: 0 for p in room["people"]}
    n_voters = {p["alias"]: 0 for p in room["people"]}
    for labels in votes.values():
        for a, label in labels.items():
            n_voters[a] += 1
            ai_votes[a] += int(label == "ai")
    _save_chat_game(room)

    for p in _chat_humans(room):
        mine = votes.get(p["alias"], {})
        reveal, score, total = [], 0, 0
        for q in room["people"]:
            if q["alias"] == p["alias"]:
                continue
            truth_is_ai = q["kind"] == "ai"
            label = mine.get(q["alias"])
            ok = None if label is None else (label == "ai") == truth_is_ai
            if ok is not None:
                total += 1
                score += int(ok)
            reveal.append({"alias": q["alias"],
                           "truth": "ai" if truth_is_ai else "human",
                           "was_acting": q["kind"] == "human_as_ai",
                           "judged_as": label, "correct": ok,
                           "ai_votes": ai_votes[q["alias"]],
                           "voters": n_voters[q["alias"]]})
        n, k = n_voters[p["alias"]], ai_votes[p["alias"]]
        if n == 0:
            won = None
        elif p["kind"] == "human_as_ai":
            won = k * 2 > n        # 過半数にAIと思わせたら勝ち
        else:
            won = k * 2 < n        # 過半数に人間と見抜かれたら勝ち
        socketio.emit("chat_result",
                      {"alias": p["alias"], "your_kind": p["kind"],
                       "score": score, "total": total,
                       "my_ai_votes": k, "my_voters": n, "you_won": won,
                       "reveal": reveal, "game_id": room["game_id"],
                       "respondent_id": "p_" + p["alias"]},
                      to=p["sid"])
    for p in room["people"]:
        if p["sid"] is not None:
            _sid_room.pop(p["sid"], None)
    _rooms.pop(room_id, None)


def _save_chat_game(room):
    if room.get("saved"):
        return
    game_id = room["game_id"]
    ai_n = sum(1 for p in room["people"] if p["kind"] == "ai")
    kind_of = {p["alias"]: p["kind"] for p in room["people"]}
    n_correct = n_total = 0
    for labels in room["votes"].values():
        for a, label in labels.items():
            n_total += 1
            n_correct += int((label == "ai") == (kind_of[a] == "ai"))
    excluded, excl_reason = _exclusion(room["log"])
    db.save_game(
        ng_dict_hash=NG.hash, reveal_mode=REVEAL_CHAT,
        turn_time_limit=room["config"]["deadline_s"],
        analysis_excluded=excluded, exclusion_reason=excl_reason,
        game_id=game_id, entry_type=CHAT_ENTRY,
        player_count=len(room["people"]),
        ai_present=ai_n > 0, ai_count=ai_n,
        ai_model=ai_backend.MODEL_NAME if ai_n else None,
        result=f"{n_correct}/{n_total}",
        ground_truth_identity=None,
        backfilled=False,
        queue_wait_ms=None, ai_switch_deadline_ms=None,
        prompt_version=room["prompt_version"],
        delay_model_version=None,     # 一斉公開のため遅延モデルは使わない
        assignment_mode=CHAT_ENTRY,
        game_config=json.dumps(room["config"], ensure_ascii=False),
        answers_visible=True,         # 変更4: チャットは全員の投稿が公開される
    )
    for p in room["people"]:
        db.save_player(game_id, "p_" + p["alias"], role=p["kind"],
                       vote_target=None, correct=None, alias=p["alias"])
    for voter, labels in room["votes"].items():
        for target, label in labels.items():
            db.save_vote(game_id, "p_" + voter, "p_" + target, label)
    # メッセージ: お題(speaker=system)→そのラウンドの投稿(reply_to=お題id)
    topic_id = {}
    for e in room["log"]:
        speaker = "system" if e["alias"] is None else "p_" + e["alias"]
        mid = db.save_message(
            game_id, e["round"], speaker, e["kind"], e["text"],
            reply_to=(topic_id.get(e["round"])
                      if e["kind"].startswith("post") else None),
            compose_time_ms=e["compose_time_ms"],
            generation_error=e.get("generation_error"))
        if e["kind"] in ("topic", "discuss_topic"):
            topic_id[e["round"]] = mid
    room["saved"] = True


def _chat_on_leave(room_id, sid):
    """チャット戦の途中退出。判定対象から外して続行する (人間が0人なら終了)。"""
    with _chat_lock:
        room = _chat_room(room_id)
        if not room:
            return
        me = _chat_me(room, sid)
        if me:
            me["left"] = True
        humans = _chat_humans(room)
        if not humans:
            _rooms.pop(room_id, None)
            return
        if me:
            for p in humans:
                socketio.emit("chat_notice",
                              {"msg": me["alias"] + " が退出しました（判定対象から外れます）"},
                              to=p["sid"])
        if room["phase"] == "proposal":
            if all(p["alias"] in room["proposals"] for p in humans):
                _chat_end_proposals(room_id)
        elif room["phase"] in ("talk", "discuss"):
            _chat_close_if_all_posted(room_id)
        elif room["phase"] == "vote":
            # 退出者への判定票は無効にする (退出者自身の票は有効のまま)。
            # これから投票する人の分は、受付時に対象から外れるので自動で落ちる
            if me:
                for labels in room["votes"].values():
                    labels.pop(me["alias"], None)
            if all(p["alias"] in room["votes"] for p in humans):
                _chat_finish(room_id)


def _ai_reply_task(room_id):
    """AI戦の回答生成タスク。遅延を挿入してから回答を送る (b1)。"""
    room = _rooms.get(room_id)
    if not room:
        return
    reply, gen_err = _ai_reply(
        [{"role": ("questioner" if h["role"] == "questioner" else "ai"),
          "text": h["text"]} for h in room["history"]],
        room["prompt_version"])
    delay_s = _reply_delay_s(reply, gen_err)
    socketio.sleep(delay_s)

    room = _rooms.get(room_id)  # 待っている間に部屋が消えていないか再確認
    if not room:
        return
    room["history"].append({
        "role": "answerer", "text": reply,
        "displayed_delay_ms": int(delay_s * 1000),
        "generation_error": gen_err,
    })
    room["turn"] += 1
    can_judge = room["turn"] >= MAX_TURNS
    socketio.emit("answer",
                  {"text": reply, "turn": room["turn"],
                   "max_turns": MAX_TURNS, "can_judge": can_judge},
                  to=room["asker"])
    _emit_spectate(room, "answer", reply)


@socketio.on("submit_question")
def _on_question(data):
    """質問者の質問を受け取る。人間戦なら回答者へ転送、AI戦なら生成タスクを起動。"""
    sid = request.sid
    room = _rooms.get(_sid_room.get(sid))
    if not room or sid != room["asker"]:
        return
    if room["turn"] >= MAX_TURNS:
        return
    text = ((data or {}).get("text") or "").strip()
    if not text:
        return
    rej = _screen_input(room["game_id"], room["turn"] + 1, text,
                        "question", identity_check=True)
    if rej:
        _emit_rejection(rej)
        return
    room["history"].append({
        "role": "questioner", "text": text,
        "compose_time_ms": (data or {}).get("compose_time_ms"),
    })
    _emit_spectate(room, "question", text)
    if room["is_ai"]:
        socketio.start_background_task(
            _ai_reply_task, _sid_room.get(sid))
    else:
        socketio.emit("question",
                      {"text": text, "turn": room["turn"] + 1,
                       "max_turns": MAX_TURNS},
                      to=room["answerer"])


@socketio.on("submit_answer")
def _on_answer(data):
    """(人間戦のみ) 回答者の回答を質問者へ転送する。ターンを1進める。"""
    sid = request.sid
    room = _rooms.get(_sid_room.get(sid))
    if not room or room["is_ai"] or sid != room["answerer"]:
        return
    text = ((data or {}).get("text") or "").strip()
    if not text:
        return
    rej = _screen_input(room["game_id"], room["turn"] + 1, text,
                        "answer", identity_check=False)
    if rej:
        _emit_rejection(rej)
        return
    room["history"].append({
        "role": "answerer", "text": text,
        "compose_time_ms": (data or {}).get("compose_time_ms"),
    })
    room["turn"] += 1
    can_judge = room["turn"] >= MAX_TURNS
    socketio.emit("answer",
                  {"text": text, "turn": room["turn"],
                   "max_turns": MAX_TURNS, "can_judge": can_judge},
                  to=room["asker"])
    socketio.emit("turn_update",
                  {"turn": room["turn"], "max_turns": MAX_TURNS},
                  to=room["answerer"])


def _save_online_game(room, guess, correct):
    """オンラインゲームをDBに保存する (人間戦・AI戦の両対応)。"""
    if room.get("saved"):
        return
    game_id = room["game_id"]
    is_ai = room["is_ai"]
    result = "human_correct" if correct else "human_wrong"
    excluded, excl_reason = _exclusion(room["history"])
    db.save_game(
        ng_dict_hash=NG.hash, reveal_mode=REVEAL_AS_READY,
        analysis_excluded=excluded, exclusion_reason=excl_reason,
        game_id=game_id, entry_type=room.get("entry_type", QUICK_ENTRY),
        player_count=2,
        ai_present=is_ai, ai_count=1 if is_ai else 0,
        ai_model=ai_backend.MODEL_NAME if is_ai else None,
        result=result,
        ground_truth_identity=room["ground_truth"],
        backfilled=room["backfilled"],
        queue_wait_ms=room["queue_wait_ms"],
        ai_switch_deadline_ms=room["deadline_ms"],
        prompt_version=room["prompt_version"],
        delay_model_version=room["delay_model_version"],
        assignment_mode=room["assignment_mode"],
        answers_visible=False,        # 変更4: 1対1/クイックは常に非表示
    )
    db.save_player(game_id, ASKER_KEY, role="human",
                   vote_target=ANSWERER_KEY, correct=correct)
    db.save_player(game_id, ANSWERER_KEY,
                   role="ai" if is_ai else "human",
                   vote_target=None, correct=None)
    turn = 0
    last_qid = None
    for h in room["history"]:
        if h["role"] == "questioner":
            turn += 1
            last_qid = db.save_message(
                game_id, turn, ASKER_KEY, "question", h["text"],
                compose_time_ms=h.get("compose_time_ms"))
        else:
            db.save_message(
                game_id, turn, ANSWERER_KEY, "answer", h["text"],
                reply_to=last_qid,
                compose_time_ms=h.get("compose_time_ms"),
                displayed_delay_ms=h.get("displayed_delay_ms"),
                generation_error=h.get("generation_error"))
    room["saved"] = True


@socketio.on("submit_judge")
def _on_judge(data):
    """質問者の判定を受け取り、保存し、参加者に結果を返す。"""
    sid = request.sid
    room = _rooms.get(_sid_room.get(sid))
    if not room or sid != room["asker"]:
        return
    guess = (data or {}).get("guess", "")
    answer = room["ground_truth"]
    correct = (guess == answer)
    _save_online_game(room, guess, correct)

    payload = {"correct": correct, "answer": answer,
               "your_guess": guess, "game_id": room["game_id"]}
    socketio.emit("result", {**payload, "you_are": "asker"}, to=room["asker"])
    if room["answerer"] is not None:
        socketio.emit("result", {**payload, "you_are": "answerer"},
                      to=room["answerer"])
    if room.get("spectator") is not None:
        socketio.emit("result", {**payload, "you_are": "spectator"},
                      to=room["spectator"])


@socketio.on("disconnect")
def _on_disconnect(*args):
    """切断時のクリーンアップ。待機列/保留部屋/部屋から除去し、相手に通知する。"""
    sid = request.sid
    with _lock:
        _sid_consent.pop(sid, None)
        for k in [k for k in _pw_tries if k[0] == sid]:
            _pw_tries.pop(k, None)
        _waiting[:] = [e for e in _waiting if e["sid"] != sid]
        for key, pending in list(_pending_private.items()):
            if pending["sid"] == sid:
                _pending_private.pop(key, None)
        for key, g in list(_pending_groups.items()):
            if g["host_sid"] == sid:
                for m in g["members"]:
                    if m != sid:
                        socketio.emit("private_error",
                                      {"msg": "ホストが退出しました"}, to=m)
                _pending_groups.pop(key, None)
            elif sid in g["members"]:
                g["members"].remove(sid)
                _broadcast_lobby(key)
    room_id = _sid_room.pop(sid, None)
    if room_id and room_id in _rooms:
        room = _rooms[room_id]
        if room.get("chat"):
            _chat_on_leave(room_id, sid)
            return
        if room.get("group"):
            if sid == room["judge"]:
                # 判定者が抜けたらゲーム終了
                for p in room["panel"]:
                    if p["sid"] is not None:
                        _sid_room.pop(p["sid"], None)
                        socketio.emit("opponent_left", {}, to=p["sid"])
                _rooms.pop(room_id, None)
            else:
                # 回答者が抜けたらパネルから外して続行
                for p in room["panel"]:
                    if p["sid"] == sid:
                        p["left"] = True
                        room["pending"].discard(p["alias"])
                # 一斉表示では締切タイマーがターンを締めるので、ここでは何もしない
                if (room["reveal_mode"] != REVEAL_TIMED
                        and room["pending"] == set() and room["turn"] >= 1):
                    socketio.emit("group_turn_complete",
                                  {"turn": room["turn"],
                                   "max_turns": MAX_TURNS,
                                   "can_judge": room["turn"] >= MAX_TURNS},
                                  to=room["judge"])
            return
        if sid == room.get("spectator"):
            # 観戦者(shuffleのホスト)が抜けてもゲームは続行できる
            room["spectator"] = None
            return
        others = [s for s in (room["asker"], room["answerer"],
                              room.get("spectator"))
                  if s is not None and s != sid]
        for other in others:
            _sid_room.pop(other, None)
            socketio.emit("opponent_left", {}, to=other)
        _rooms.pop(room_id, None)


if __name__ == "__main__":
    # ローカル開発用の起動 (本番は gunicorn 経由: render.yaml 参照)
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port,
                 debug=os.environ.get("FLASK_DEBUG", "1") == "1")
