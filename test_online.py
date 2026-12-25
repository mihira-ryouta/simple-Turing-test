# -*- coding: utf-8 -*-
"""
test_online.py ― アップグレード版の自動テスト。

検証すること:
  1. スキーマ: 計測列が games/messages に存在する
  2. 人対人: force=human 2人がマッチし、質問→回答→判定→保存
     (compose_time_ms / char_count / ground_truth='human' が記録される)
  3. 強制AI戦: force=ai で即マッチ、ダミーAIが返答し、判定→保存
     (displayed_delay_ms / assignment_mode='forced' が記録される)
  4. W切替: αドローで人間を引いた待機者が、W到達でAI戦へ切替
     (backfilled=1 が記録される)

注意:
  - SocketIOTestClient はサーバーロジックのみ保証する。ネットワーク伝送と
    ブラウザJSは保証しないので、実機確認(2タブ)は別途必須。
  - GAME_FAST_DELAY=1 で遅延をほぼゼロにしてテストする。
    研究データ収集時にこの環境変数を設定してはならない。

実行: python test_online.py
"""

import json
import os
import time

# アプリを import する前に環境を整える
os.environ["GAME_FAST_DELAY"] = "1"          # 遅延ほぼゼロ (テスト専用)
os.environ["GAME_DB_PATH"] = "test_game.db"  # 本物のDBを汚さない
if os.path.exists("test_game.db"):
    os.remove("test_game.db")

# テスト用のNG辞書 (本番の ng_words.txt は使わない)
import tempfile  # noqa: E402
_ng_tmp = tempfile.NamedTemporaryFile(
    "w", suffix=".txt", delete=False, encoding="utf-8")
_ng_tmp.write("テスト用\n=== [word] ===\nばか\n\n=== [sentence] ===\nしね.{0,4}(よ|や)\n")
_ng_tmp.close()
os.environ["NG_WORDS_FILE"] = _ng_tmp.name
os.environ.pop("GEMINI_API_KEY", None)  # 必ずダミー応答 (no_api_key) で走らせる

import app as app_module  # noqa: E402
import database as db     # noqa: E402

app = app_module.app
socketio = app_module.socketio

PASS, FAIL = 0, 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [OK] {name}")
    else:
        FAIL += 1
        print(f"  [NG] {name}")


def drain(client):
    """受信イベントを {イベント名: [args, ...]} に整形して返す。"""
    out = {}
    for pkt in client.get_received():
        out.setdefault(pkt["name"], []).append(
            pkt["args"][0] if pkt["args"] else {})
    return out


def wait_for(client, event, timeout=5.0):
    """指定イベントが届くまでポーリングする (バックグラウンドタスク対策)。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = drain(client)
        if event in got:
            return got[event][-1]
        time.sleep(0.1)
    return None


def db_row(sql, args=()):
    with db._conn() as conn:
        return conn.execute(sql, args).fetchone()


def db_rows(sql, args=()):
    with db._conn() as conn:
        return conn.execute(sql, args).fetchall()


_buf = {}


def wait_ev(client, event, timeout=5.0):
    """wait_for と違い、同時に届いた他のイベントを捨てずに取っておく。"""
    q = _buf.setdefault(id(client), [])
    deadline = time.time() + timeout
    while True:
        for pkt in client.get_received():
            q.append((pkt["name"], pkt["args"][0] if pkt["args"] else {}))
        for i, (name, arg) in enumerate(q):
            if name == event:
                del q[i]
                return arg
        if time.time() > deadline:
            return None
        time.sleep(0.05)


def new_consent():
    """同意画面で両方にチェックして同意した、のと同じ同意IDを1つ作る。"""
    r = app.test_client().post("/consent", json={
        "age_confirmed": True, "terms_agreed": True,
        "consent_version": app_module.CONSENT_VERSION})
    return r.get_json()["consent_id"]


def host_private(client, password, mode):
    """ホストが1対1の部屋を作り、招待トークンを返す。"""
    client.emit("create_private", {"password": password, "mode": mode,
                                   "consent_id": new_consent()})
    inv = wait_ev(client, "invite_created", 2)
    return inv["token"] if inv else None


def host_group(client, password, **cfg):
    """ホストがグループ部屋を作り、(ロビー, 招待トークン) を返す。"""
    client.emit("create_group", {"password": password,
                                 "consent_id": new_consent(), **cfg})
    lb = wait_ev(client, "group_lobby", 2)
    inv = wait_ev(client, "invite_created", 2)
    return lb, (inv["token"] if inv else None)


def guest_join(client, token, password):
    client.emit("join_private", {"token": token, "password": password,
                                 "consent_id": new_consent()})


# ============================================================
print("1. スキーマ検証")
with db._conn() as conn:
    game_cols = {r[1] for r in conn.execute("PRAGMA table_info(games)")}
    msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
for col in ("ground_truth_identity", "backfilled", "queue_wait_ms",
            "ai_switch_deadline_ms", "prompt_version",
            "delay_model_version", "assignment_mode", "debriefed"):
    check(f"games.{col}", col in game_cols)
for col in ("char_count", "compose_time_ms", "displayed_delay_ms"):
    check(f"messages.{col}", col in msg_cols)

# ============================================================
print("2. 人対人 (force=human ×2)")
c1 = socketio.test_client(app)
c2 = socketio.test_client(app)
c1.emit("join_quick", {"force": "human"})
time.sleep(0.2)
c2.emit("join_quick", {"force": "human"})
time.sleep(0.3)

m1 = wait_for(c1, "match_found", 2)
m2 = wait_for(c2, "match_found", 2)
check("両者に match_found", m1 is not None and m2 is not None)
roles = {m1["role"], m2["role"]}
check("役割は asker と answerer", roles == {"asker", "answerer"})

asker, answerer = (c1, c2) if m1["role"] == "asker" else (c2, c1)
for turn in range(app_module.MAX_TURNS):
    asker.emit("submit_question",
               {"text": f"質問{turn+1}です", "compose_time_ms": 4000 + turn})
    q = wait_for(answerer, "question", 2)
    check(f"回答者が質問{turn+1}を受信", q is not None)
    answerer.emit("submit_answer",
                  {"text": f"回答{turn+1}だよ", "compose_time_ms": 6000 + turn})
    a = wait_for(asker, "answer", 2)
    check(f"質問者が回答{turn+1}を受信", a is not None)
check("最終ターンで can_judge", a and a.get("can_judge") is True)

asker.emit("submit_judge", {"guess": "human"})
r1 = wait_for(asker, "result", 2)
r2 = wait_for(answerer, "result", 2)
check("両者に result", r1 is not None and r2 is not None)
check("人間判定は正解", r1 and r1["correct"] is True)

g = db_row("SELECT * FROM games WHERE game_id=?", (r1["game_id"],))
check("ground_truth_identity='human'", g["ground_truth_identity"] == "human")
check("assignment_mode='forced'", g["assignment_mode"] == "forced")
check("backfilled=0", g["backfilled"] == 0)
msgs = db_rows("SELECT * FROM messages WHERE game_id=? ORDER BY id",
               (r1["game_id"],))
check("メッセージ10件保存", len(msgs) == app_module.MAX_TURNS * 2)
check("質問に compose_time_ms",
      all(m["compose_time_ms"] is not None for m in msgs
          if m["kind"] == "question"))
check("回答に compose_time_ms (人間)",
      all(m["compose_time_ms"] is not None for m in msgs
          if m["kind"] == "answer"))
check("全発言に char_count",
      all(m["char_count"] == len(m["content"]) for m in msgs))
c1.disconnect()
c2.disconnect()

# ============================================================
print("3. 強制AI戦 (force=ai)")
c3 = socketio.test_client(app)
c3.emit("join_quick", {"force": "ai"})
m3 = wait_for(c3, "match_found", 2)
check("即 match_found", m3 is not None)
check("人間は質問者固定 (b2)", m3 and m3["role"] == "asker")

for turn in range(app_module.MAX_TURNS):
    c3.emit("submit_question",
            {"text": f"3番への質問{turn+1}", "compose_time_ms": 5000})
    a = wait_for(c3, "answer", 5)
    check(f"AI回答{turn+1}を受信", a is not None)

c3.emit("submit_judge", {"guess": "ai"})
r3 = wait_for(c3, "result", 2)
check("result 受信・AI判定は正解", r3 is not None and r3["correct"] is True)

g3 = db_row("SELECT * FROM games WHERE game_id=?", (r3["game_id"],))
check("ground_truth_identity='ai'", g3["ground_truth_identity"] == "ai")
check("assignment_mode='forced'", g3["assignment_mode"] == "forced")
check("prompt_version 記録", g3["prompt_version"] is not None)
check("delay_model_version 記録", g3["delay_model_version"] is not None)
ai_msgs = db_rows(
    "SELECT * FROM messages WHERE game_id=? AND kind='answer'",
    (r3["game_id"],))
check("AI回答に displayed_delay_ms",
      all(m["displayed_delay_ms"] is not None for m in ai_msgs))
check("AI回答に compose_time_ms なし",
      all(m["compose_time_ms"] is None for m in ai_msgs))
c3.disconnect()

# ============================================================
print("4. W切替 (αドロー・人間ドロー→タイムアウト→AI補填)")
app_module.ALPHA_AI = 0.0  # 必ず「人間」を引かせる (GAME_FAST_DELAYでW=0.5秒)
c4 = socketio.test_client(app)
c4.emit("join_quick", {})
m4 = wait_for(c4, "match_found", 5)  # 相手がいないのでW到達でAI戦へ
check("W到達でAI戦へ切替", m4 is not None and m4["role"] == "asker")

c4.emit("submit_question", {"text": "こんにちは", "compose_time_ms": 3000})
a4 = wait_for(c4, "answer", 5)
check("補填AIが応答", a4 is not None)
for turn in range(app_module.MAX_TURNS - 1):
    c4.emit("submit_question", {"text": f"追加質問{turn}", "compose_time_ms": 3000})
    wait_for(c4, "answer", 5)
c4.emit("submit_judge", {"guess": "human"})
r4 = wait_for(c4, "result", 2)
check("result 受信", r4 is not None)

g4 = db_row("SELECT * FROM games WHERE game_id=?", (r4["game_id"],))
check("backfilled=1 (沈黙補填の禁止)", g4["backfilled"] == 1)
check("assignment_mode='random'", g4["assignment_mode"] == "random")
check("ai_switch_deadline_ms 記録", g4["ai_switch_deadline_ms"] is not None)
check("queue_wait_ms 記録", g4["queue_wait_ms"] is not None)
c4.disconnect()

# ============================================================
print("5. プライベートマッチ (humanモード)")
h1 = socketio.test_client(app)
g1 = socketio.test_client(app)
tok5 = host_private(h1, "neko123", "human")
check("invite_created 受信 (招待トークン)", tok5 is not None and len(tok5) >= 22)

# 誤った合言葉では入れない
bad = socketio.test_client(app)
guest_join(bad, tok5, "inu999")
err = wait_for(bad, "private_error", 2)
check("誤合言葉は private_error", err is not None and err.get("retry") is True)
bad.disconnect()

# 存在しないトークンでは入れない
bad2 = socketio.test_client(app)
guest_join(bad2, "nonexistent-token", "neko123")
check("無効なトークンは private_error", wait_for(bad2, "private_error", 2) is not None)
bad2.disconnect()

guest_join(g1, tok5, "neko123")
mh = wait_for(h1, "match_found", 2)
mg = wait_for(g1, "match_found", 2)
check("両者に match_found", mh is not None and mg is not None)
check("役割は asker/answerer", {mh["role"], mg["role"]} == {"asker", "answerer"})

p_asker, p_answerer = (h1, g1) if mh["role"] == "asker" else (g1, h1)
for turn in range(app_module.MAX_TURNS):
    p_asker.emit("submit_question",
                 {"text": f"P質問{turn+1}", "compose_time_ms": 3000})
    assert wait_for(p_answerer, "question", 2) is not None
    p_answerer.emit("submit_answer",
                    {"text": f"P回答{turn+1}", "compose_time_ms": 4000})
    a = wait_for(p_asker, "answer", 2)
check("5ターン完走", a is not None and a.get("can_judge") is True)
p_asker.emit("submit_judge", {"guess": "human"})
rp = wait_for(p_asker, "result", 2)
check("判定は正解 (human)", rp is not None and rp["correct"] is True)
gp = db_row("SELECT * FROM games WHERE game_id=?", (rp["game_id"],))
check("entry_type='private'", gp["entry_type"] == "private")
check("assignment_mode='private_human'", gp["assignment_mode"] == "private_human")
h1.disconnect()
g1.disconnect()

# ============================================================
print("6. プライベートマッチ (shuffleモード・AI側)")
app_module.PRIVATE_SHUFFLE_AI_P = 1.0  # 必ずAIを引かせる
h2 = socketio.test_client(app)
g2 = socketio.test_client(app)
tok6 = host_private(h2, "tori77", "shuffle")
guest_join(g2, tok6, "tori77")
mh2 = wait_for(h2, "match_found", 2)
mg2 = wait_for(g2, "match_found", 2)
check("ホストは観戦者", mh2 is not None and mh2["role"] == "spectator")
check("ゲストは質問者", mg2 is not None and mg2["role"] == "asker")

for turn in range(app_module.MAX_TURNS):
    g2.emit("submit_question",
            {"text": f"S質問{turn+1}", "compose_time_ms": 3500})
    a2 = wait_for(g2, "answer", 5)
    check(f"AI回答{turn+1}をゲストが受信", a2 is not None)
sp = wait_for(h2, "spect_message", 2)
check("観戦者に会話が中継される", sp is not None)

g2.emit("submit_judge", {"guess": "ai"})
rg = wait_for(g2, "result", 2)
rh = wait_for(h2, "result", 2)
check("ゲストに result", rg is not None and rg["correct"] is True)
check("観戦者にも result", rh is not None and rh.get("you_are") == "spectator")
gs = db_row("SELECT * FROM games WHERE game_id=?", (rg["game_id"],))
check("entry_type='private'", gs["entry_type"] == "private")
check("assignment_mode='private_shuffle'", gs["assignment_mode"] == "private_shuffle")
check("ground_truth='ai'", gs["ground_truth_identity"] == "ai")
check("prompt_version 記録", gs["prompt_version"] is not None)
h2.disconnect()
g2.disconnect()

# ============================================================
print("7. プライベートマッチ (shuffleモード・人間側)")
app_module.PRIVATE_SHUFFLE_AI_P = 0.0  # 必ずホスト(人間)を引かせる
h3 = socketio.test_client(app)
g3 = socketio.test_client(app)
tok7 = host_private(h3, "kuma5", "shuffle")
guest_join(g3, tok7, "kuma5")
mh3 = wait_for(h3, "match_found", 2)
mg3 = wait_for(g3, "match_found", 2)
check("ホストは回答者", mh3 is not None and mh3["role"] == "answerer")
check("ゲストは質問者", mg3 is not None and mg3["role"] == "asker")
g3.emit("submit_question", {"text": "友達?", "compose_time_ms": 2000})
check("ホストが質問受信", wait_for(h3, "question", 2) is not None)
h3.emit("submit_answer", {"text": "さあね", "compose_time_ms": 3000})
check("ゲストが回答受信", wait_for(g3, "answer", 2) is not None)
h3.disconnect()
g3.disconnect()

# ============================================================
print("8. グループ戦 (人間3 + AI1 + AIのふり1・配役あり)")
gh = socketio.test_client(app)   # ホスト
ga = socketio.test_client(app)   # ゲスト1
gb = socketio.test_client(app)   # ゲスト2
lb, tok8 = host_group(gh, "mura8", humans=3, ai_count=1, human_as_ai=1,
                      roleplay=True)
check("ロビー作成 (1/3)", lb is not None and lb["joined"] == 1)
guest_join(ga, tok8, "mura8")
lb2 = wait_for(gh, "group_lobby", 2)
check("ロビー更新 (2/3)", lb2 is not None and lb2["joined"] == 2)
guest_join(gb, tok8, "mura8")
time.sleep(0.3)

clients = {"host": gh, "a": ga, "b": gb}
starts = {}
for name, c in clients.items():
    starts[name] = wait_for(c, "group_started", 3)
check("全員に group_started", all(s is not None for s in starts.values()))
judges = [n for n, s in starts.items() if s["role"] == "judge"]
answerers = [n for n, s in starts.items() if s["role"] == "answerer"]
check("判定者1人・回答者2人(人間)", len(judges) == 1 and len(answerers) == 2)
check("判定者のパネルは3枠 (人間2+AI1)",
      len(starts[judges[0]]["aliases"]) == 3)
check("AIのふり役が1人",
      sum(1 for n in answerers if starts[n]["act_as_ai"]) == 1)
check("配役が全回答者に配布",
      all(starts[n]["persona"] for n in answerers))

judge_c = clients[judges[0]]
for turn in range(app_module.MAX_TURNS):
    judge_c.emit("submit_group_question",
                 {"text": f"G質問{turn+1}", "compose_time_ms": 3000})
    for n in answerers:
        q = wait_for(clients[n], "group_question", 3)
        assert q is not None, f"{n} が質問{turn+1}を未受信"
        clients[n].emit("submit_group_answer",
                        {"text": f"{n}の回答{turn+1}", "compose_time_ms": 4000})
    tc = wait_for(judge_c, "group_turn_complete", 6)
    check(f"ターン{turn+1}完了 (AI含む全回答が揃う)", tc is not None)
check("最終ターンで can_judge", tc and tc.get("can_judge") is True)

# 全部 "human" とラベル → AI1体ぶんだけ不正解 = 2/3
aliases = starts[judges[0]]["aliases"]
judge_c.emit("submit_group_judgement",
             {"labels": {a: "human" for a in aliases}})
rj = wait_for(judge_c, "group_result", 3)
check("判定者に group_result", rj is not None and rj["you_are"] == "judge")
check("スコア 2/3 (AIのみ外す)", rj and rj["score"] == 2 and rj["total"] == 3)
ra = [wait_for(clients[n], "group_result", 3) for n in answerers]
check("回答者にも group_result", all(r is not None for r in ra))
haa_res = next(r for r in ra if r["your_kind"] == "human_as_ai")
check("AIのふり役: humanと判定され敗北", haa_res["you_won"] is False)

gg = db_row("SELECT * FROM games WHERE game_id=?", (rj["game_id"],))
check("entry_type='private_group'", gg["entry_type"] == "private_group")
check("result='2/3'", gg["result"] == "2/3")
check("prompt_version='rp-v1' (配役)", gg["prompt_version"] == "rp-v1")
prs = db_rows("SELECT * FROM players WHERE game_id=?", (rj["game_id"],))
check("players 4行 (判定者+パネル3)", len(prs) == 4)
roles = sorted(p["role"] for p in prs)
check("役割构成 human×2, ai, human_as_ai",
      roles == ["ai", "human", "human", "human_as_ai"])
check("パネルに judged_as 記録",
      all(p["judged_as"] == "human" for p in prs if p["alias"] != "判定者"))
check("配役 persona 記録",
      all(p["persona"] for p in prs if p["role"] != "human" or p["alias"] != "判定者"))
gmsgs = db_rows("SELECT * FROM messages WHERE game_id=? ORDER BY id",
                (rj["game_id"],))
check("メッセージ 5質問+15回答",
      sum(1 for m in gmsgs if m["kind"] == "question") == 5
      and sum(1 for m in gmsgs if m["kind"] == "answer") == 15)
check("AI回答に displayed_delay_ms",
      all(m["displayed_delay_ms"] is not None for m in gmsgs
          if m["kind"] == "answer" and m["compose_time_ms"] is None))
gh.disconnect(); ga.disconnect(); gb.disconnect()

# ============================================================
print("9. グループ戦の異常系")
e1 = socketio.test_client(app)
lb9, _ = host_group(e1, "solo", humans=2, ai_count=0, human_as_ai=0,
                    roleplay=False)
e1.emit("start_group", {"key": lb9["key"]})
err_solo = wait_for(e1, "private_error", 2)
check("1人では開始不可", err_solo is not None)
e2 = socketio.test_client(app)
e2.emit("create_group", {"password": "solo", "humans": 2, "ai_count": 1,
                         "human_as_ai": 0})
errd = wait_for(e2, "private_error", 2)
check("同意なしではグループ部屋を作れない",
      errd is not None and errd.get("need_consent") is True)
e1.disconnect(); e2.disconnect()

# ============================================================
print("10. チャット戦 (人間3 + AI1 + AIのふり1・お題案あり・締切で下書き自動投稿)")

# テスト用に2秒の締切を許可する (本番の選択肢は30秒〜)
app_module.CHAT_DEADLINE_CHOICES_S = (2,) + app_module.CHAT_DEADLINE_CHOICES_S
ch = socketio.test_client(app)
ca = socketio.test_client(app)
cb = socketio.test_client(app)
chats = {"host": ch, "a": ca, "b": cb}
lb10, tok10 = host_group(ch, "chat10", game="chat", humans=3, ai_count=1,
                         human_as_ai=1, rounds=3, deadline_s=2, char_limit=40,
                         topic_source="submitted")
check("チャット部屋のロビー作成", lb10 is not None and tok10 is not None)
guest_join(ca, tok10, "chat10")
guest_join(cb, tok10, "chat10")
cs = {n: wait_ev(c, "chat_started", 3) for n, c in chats.items()}
check("全員に chat_started", all(cs.values()))
check("参加者は4人 (人間3+AI1)", len(cs["host"]["aliases"]) == 4)
check("AIのふり役が1人", sum(1 for s in cs.values() if s["act_as_ai"]) == 1)
check("全員にお題募集", all(wait_ev(c, "chat_proposal", 3) for c in chats.values()))

ca.emit("chat_propose", {"text": "AIについてどう思う"})
rej = wait_ev(ca, "chat_propose_result", 2)
check("正体に関わるお題案は拒否", rej is not None and rej["ok"] is False)
for n, c in chats.items():
    c.emit("chat_propose", {"text": f"{n}のお題"})
total_rounds = 3 + app_module.CHAT_DISCUSS_ROUNDS
topics = []
for r in range(1, total_rounds + 1):
    rounds = {n: wait_ev(c, "chat_round", 10) for n, c in chats.items()}
    assert all(rounds.values()), f"ラウンド{r}が未着"
    topics.append(rounds["host"]["topic"])
    for n, c in chats.items():
        if r == 1 and n == "host":
            c.emit("chat_draft", {"text": "書きかけの文"})  # 投稿せずに締切を迎える
        elif r == 2 and n == "a":
            # NGの下書きを2回書いてから普通に投稿 → 締切時に最後の1件だけ ng_draft で残る
            c.emit("chat_draft", {"text": "ば か"})
            c.emit("chat_draft", {"text": "バカだよ"})
            time.sleep(0.1)
            c.emit("chat_post", {"text": f"{n}の投稿{r}", "compose_time_ms": 5000})
        else:
            c.emit("chat_post", {"text": f"{n}の投稿{r}" + "あ" * 50,
                                 "compose_time_ms": 5000})
    rv = wait_ev(ch, "chat_reveal", 30)
    check(f"ラウンド{r}: 4人分が一斉公開", rv is not None and len(rv["posts"]) == 4)
    if r == 1:
        mine = next(p for p in rv["posts"] if p["alias"] == cs["host"]["alias"])
        check("締切時の下書きが自動投稿される", mine["text"] == "書きかけの文")
        check("文字上限(40)で切られる",
              all(len(p["text"]) <= 40 for p in rv["posts"]))
    for c in (ca, cb):
        wait_ev(c, "chat_reveal", 5)
check("お題案3つが雑談お題に使われる",
      sorted(topics[:3]) == ["aのお題", "bのお題", "hostのお題"])
check("詰めラウンドのお題", topics[3:] == app_module.CHAT_DISCUSS_TOPICS)

for n, c in chats.items():
    v = wait_ev(c, "chat_vote", 5)
    assert v is not None, f"{n} に chat_vote が来ない"
    check(f"{n}: 判定対象は自分以外の3人",
          len(v["aliases"]) == 3 and cs[n]["alias"] not in v["aliases"])
    c.emit("chat_vote", {"labels": {a: "human" for a in v["aliases"]}})
res = {n: wait_ev(c, "chat_result", 5) for n, c in chats.items()}
check("全員に chat_result", all(res.values()))
check("全員 human 判定 → 各自 2/3 (AIだけ外す)",
      all(r["score"] == 2 and r["total"] == 3 for r in res.values()))
haa_r = next(r for n, r in res.items() if cs[n]["act_as_ai"])
check("AIのふり役: 全員にhumanと判定され敗北", haa_r["you_won"] is False)

gid = res["host"]["game_id"]
cg = db_row("SELECT * FROM games WHERE game_id=?", (gid,))
check("entry_type='private_chat'", cg["entry_type"] == "private_chat")
check("result='6/9'", cg["result"] == "6/9")
import json  # noqa: E402
gc = json.loads(cg["game_config"])
check("game_config に打鍵速度とAI上限",
      gc["cps"] > 0 and 10 <= gc["ai_char_cap"] <= 40)
check("votes 9行", len(db_rows("SELECT * FROM votes WHERE game_id=?", (gid,))) == 9)
check("players 4行", len(db_rows("SELECT * FROM players WHERE game_id=?", (gid,))) == 4)
cm = db_rows("SELECT * FROM messages WHERE game_id=? ORDER BY id", (gid,))
kinds = [m["kind"] for m in cm]
check("お題案3・お題3・詰めお題2",
      kinds.count("topic_proposal") == 3 and kinds.count("topic") == 3
      and kinds.count("discuss_topic") == 2)
check("投稿20件 (うち下書き自動投稿1)",
      sum(1 for k in kinds if k.startswith("post")) == 20
      and kinds.count("post_auto") == 1)
check("投稿はお題に reply_to で紐づく",
      all(m["reply_to"] is not None for m in cm if m["kind"].startswith("post")))
ngd = db_rows("SELECT * FROM blocked_inputs WHERE game_id=? AND reason='ng_draft'",
              (gid,))
check("NG下書きは1人1ラウンド最後の1件だけ記録",
      len(ngd) == 1 and ngd[0]["raw_text"] == "バカだよ" and ngd[0]["turn"] == 2)
check("NG下書きは公開されない",
      all("バカ" not in (m["content"] or "") for m in cm))
ch.disconnect(); ca.disconnect(); cb.disconnect()

# ============================================================
print("11. 変更1: 正規化とNG辞書 (単語/文)")
import ng_store  # noqa: E402
NG = app_module.NG
for s in ("バカ", "ﾊﾞｶ", "ば か", "ば・か", "ＢＡ ばか", "バ　カ！"):
    check(f"[word] 表記ゆれをブロック: {s!r}", NG.match(s) == "word")
for s in ("シ ネ よ", "しねーや"[:2] + "や", "ｼﾈ!!よ"):
    check(f"[sentence] パターンをブロック: {s!r}", NG.match(s) == "sentence")
for s in ("こんにちは", "しねまに行こう", "はかせになりたい"):
    check(f"通常の文は通す: {s!r}", NG.match(s) is None)
check("辞書ハッシュは SHA-256 (64桁)", len(NG.hash) == 64)
fq = app_module._forbidden_question_reason
for s in ("ＡＩですか？", "えーあいなの", "ロ ボ ッ ト?", "あなた人間？", "にんげんですか",
          "中の人いる？", "Chat GPT使ってる？"):
    check(f"正体を聞く質問を検出: {s!r}", fq(s) is not None)
for s in ("好きな食べ物は？", "休みの日は何してる？"):
    check(f"普通の質問は通す: {s!r}", fq(s) is None)

# ============================================================
print("12. 変更1: 入力フィルタ (1対1・AI戦)")
c5 = socketio.test_client(app)
c5.emit("join_quick", {"force": "ai"})
wait_for(c5, "match_found", 2)
c5.emit("submit_question", {"text": "おまえ ﾊﾞｶ？", "compose_time_ms": 1000})
got = {}
time.sleep(0.4)
got = drain(c5)
check("NG質問は input_rejected", "input_rejected" in got)
check("NG質問は送信されない (answer が来ない)", "answer" not in got)
check("NG拒否の文言に入力内容を含めない",
      "ﾊﾞｶ" not in got["input_rejected"][0]["msg"])
c5.emit("submit_question", {"text": "ＡＩなの？", "compose_time_ms": 1000})
time.sleep(0.4)
got = drain(c5)
check("正体を聞く質問は question_rejected (書き直し)",
      "question_rejected" in got and got["question_rejected"][0]["restore"] is True)
check("正体を聞く質問も送信されない", "answer" not in got)
for turn in range(app_module.MAX_TURNS):
    c5.emit("submit_question", {"text": f"12番の質問{turn+1}", "compose_time_ms": 1000})
    wait_for(c5, "answer", 5)
c5.emit("submit_judge", {"guess": "ai"})
r5 = wait_for(c5, "result", 2)
gid5 = r5["game_id"]
b5 = db_rows("SELECT * FROM blocked_inputs WHERE game_id=? ORDER BY id", (gid5,))
check("blocked_inputs に2件 (ng_word, identity_question)",
      [b["reason"] for b in b5] == ["ng_word", "identity_question"])
check("blocked_inputs に原文・ターン・辞書ハッシュ",
      b5[0]["raw_text"] == "おまえ ﾊﾞｶ？" and b5[0]["turn"] == 1
      and b5[0]["ng_dict_hash"] == NG.hash and b5[0]["match_kind"] == "word")
g5 = db_row("SELECT * FROM games WHERE game_id=?", (gid5,))
check("games.ng_dict_hash 記録", g5["ng_dict_hash"] == NG.hash)
check("ダミー応答のゲームは除外印 (no_api_key)",
      g5["analysis_excluded"] == 1 and g5["exclusion_reason"] == "no_api_key")
m5 = db_rows("SELECT * FROM messages WHERE game_id=? AND kind='answer'", (gid5,))
check("ダミー応答の発言に generation_error",
      all(m["generation_error"] == "no_api_key" for m in m5))
check("はじいた質問は messages に入らない",
      len(db_rows("SELECT * FROM messages WHERE game_id=? AND kind='question'",
                  (gid5,))) == app_module.MAX_TURNS)
c5.disconnect()

# ============================================================
print("13. 変更1: 入力フィルタ (人間の回答者)")
d1 = socketio.test_client(app)
d2 = socketio.test_client(app)
d1.emit("join_quick", {"force": "human"})
time.sleep(0.2)
d2.emit("join_quick", {"force": "human"})
md1 = wait_for(d1, "match_found", 2)
wait_for(d2, "match_found", 2)
q_c, a_c = (d1, d2) if md1["role"] == "asker" else (d2, d1)
q_c.emit("submit_question", {"text": "好きな色は？", "compose_time_ms": 1000})
wait_for(a_c, "question", 2)
a_c.emit("submit_answer", {"text": "しねよ", "compose_time_ms": 1000})
time.sleep(0.3)
check("NG回答は回答者に input_rejected", wait_for(a_c, "input_rejected", 1) is not None)
check("NG回答は質問者に届かない", "answer" not in drain(q_c))
a_c.emit("submit_answer", {"text": "青かな", "compose_time_ms": 1000})
check("書き直した回答は届く", wait_for(q_c, "answer", 2) is not None)
d1.disconnect(); d2.disconnect()

# ============================================================
print("14. 変更1: AI出力のセーフティブロック")
import ai_backend  # noqa: E402


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _safety_raises(resp):
    try:
        ai_backend._check_safety(resp)
        return False
    except ai_backend.SafetyBlocked:
        return True


check("finish_reason=SAFETY を検出", _safety_raises(
    _Obj(prompt_feedback=None,
         candidates=[_Obj(finish_reason=_Obj(name="SAFETY"))])))
check("prompt_feedback.block_reason を検出", _safety_raises(
    _Obj(prompt_feedback=_Obj(block_reason=_Obj(name="PROHIBITED_CONTENT")),
         candidates=[])))
check("finish_reason=STOP は通す", not _safety_raises(
    _Obj(prompt_feedback=None,
         candidates=[_Obj(finish_reason=_Obj(name="STOP"))])))

_orig = ai_backend.generate_reply_result
ai_backend.generate_reply_result = (
    lambda h, prompt_version=None, persona=None: ("危ない本文", ai_backend.GEN_SAFETY_BLOCK))
c6 = socketio.test_client(app)
c6.emit("join_quick", {"force": "ai"})
wait_for(c6, "match_found", 2)
c6.emit("submit_question", {"text": "なにか話して", "compose_time_ms": 1000})
a6 = wait_for(c6, "answer", 5)
check("ブロックされた応答は表示せず（時間切れ）",
      a6 is not None and a6["text"] == "（時間切れ）")
ai_backend.generate_reply_result = _orig
for turn in range(app_module.MAX_TURNS - 1):
    c6.emit("submit_question", {"text": f"続き{turn}", "compose_time_ms": 1000})
    wait_for(c6, "answer", 5)
c6.emit("submit_judge", {"guess": "ai"})
r6 = wait_for(c6, "result", 2)
g6 = db_row("SELECT * FROM games WHERE game_id=?", (r6["game_id"],))
check("analysis_excluded=1, 理由に safety_block",
      g6["analysis_excluded"] == 1
      and g6["exclusion_reason"].split(",")[0] == "safety_block")
m6 = db_row("SELECT * FROM messages WHERE game_id=? AND kind='answer' ORDER BY id",
            (r6["game_id"],))
check("ブロック本文はDBにも残らない",
      m6["content"] == "（時間切れ）" and m6["char_count"] == 0
      and m6["generation_error"] == "safety_block")
c6.disconnect()

# ============================================================
print("15. 変更1: 書き出し (summary / NG原文は別扱い)")
ex = db.build_export()
check("通常出力に NG原文が入らない",
      all(b["reason"] == "identity_question" for b in ex["blocked_inputs"])
      and "ng_texts" not in ex)
check("summary が最後のキー", list(ex.keys())[-1] == "summary")
check("summary にはじいた件数 (理由別)",
      ex["summary"]["blocked"].get("ng_word", 0) >= 2
      and ex["summary"]["blocked"].get("ng_draft") == 1
      # 10番のお題案「AIについてどう思う」+ 12番の「ＡＩなの？」
      and ex["summary"]["blocked"].get("identity_question") == 2)
check("summary に正体を聞く質問の本文一覧",
      any(q["text"] == "ＡＩなの？" for q in ex["summary"]["identity_questions"]))
ex2 = db.build_export(include_ng_text=True)
check("include_ng_text=True で ng_texts に原文",
      {b["raw_text"] for b in ex2["ng_texts"]} >= {"おまえ ﾊﾞｶ？", "しねよ", "バカだよ"})
os.environ["EXPORT_TOKEN"] = "test-token"
hc = app.test_client()
check("/admin/export はトークンなしで403",
      hc.get("/admin/export").status_code == 403)
rj1 = hc.get("/admin/export?token=test-token").get_json()
check("/admin/export 既定は ng_texts なし", "ng_texts" not in rj1 and "summary" in rj1)
rj2 = hc.get("/admin/export?token=test-token&include_ng_text=1").get_json()
check("/admin/export?include_ng_text=1 で ng_texts あり", len(rj2["ng_texts"]) >= 3)

# ============================================================
print("16. 変更1: シングル(HTTP)の入力フィルタ")
sc = app.test_client()
sc.post("/start", json={})
rs = sc.post("/ask", json={"question": "ＢＡ ばか"})
check("シングル: NG質問は400・restore=False",
      rs.status_code == 400 and rs.get_json()["rejected"] == "ng"
      and rs.get_json()["restore"] is False)
rs = sc.post("/ask", json={"question": "ロボットなの？"})
check("シングル: 正体を聞く質問は restore=True",
      rs.status_code == 400 and rs.get_json()["restore"] is True)
rs = sc.post("/ask", json={"question": "趣味は？"})
check("シングル: 通常の質問は通る", rs.status_code == 200)

# ============================================================
print("17. 変更2: パネル戦の一斉表示 (人間2 + AI2・制限1秒)")
# テスト用に1秒の制限時間を許可する (本番の選択肢は30秒〜)
app_module.TURN_TIME_LIMIT_CHOICES_S = (1,) + app_module.TURN_TIME_LIMIT_CHOICES_S
app_module.P_AI_TIMEOUT = 0.0
LIMIT = 1
t1 = socketio.test_client(app)
t2 = socketio.test_client(app)
bad_cfg = socketio.test_client(app)
bad_cfg.emit("create_group", {"password": "bad17", "humans": 2, "ai_count": 1,
                              "reveal_mode": "timed_reveal", "turn_time_limit": 7,
                              "consent_id": new_consent()})
check("選択肢にない制限時間は拒否", wait_ev(bad_cfg, "private_error", 2) is not None)
bad_cfg.disconnect()
_, tok17 = host_group(t1, "ichi17", humans=2, ai_count=2, human_as_ai=0,
                      reveal_mode="timed_reveal", turn_time_limit=LIMIT)
guest_join(t2, tok17, "ichi17")
st = {"t1": wait_ev(t1, "group_started", 3), "t2": wait_ev(t2, "group_started", 3)}
check("group_started に表示方法と制限時間",
      all(s and s["reveal_mode"] == "timed_reveal" and s["turn_time_limit"] == LIMIT
          for s in st.values()))
jc, ac = (t1, t2) if st["t1"]["role"] == "judge" else (t2, t1)
ans_alias = st["t2" if jc is t1 else "t1"]["alias"]
room17 = next(r for r in app_module._rooms.values()
              if r.get("group") and r["game_id"] and r["reveal_mode"] == "timed_reveal"
              and not r["saved"])


def timed_turn(n, human_answers=True, expect_ai_timeout=False):
    """1ターン回して (reveal, 経過秒, 判定者が締切前に受けたイベント名) を返す。"""
    t0 = time.time()
    jc.emit("submit_group_question", {"text": f"一斉質問{n}", "compose_time_ms": 1000})
    q = wait_ev(ac, "group_question", 2)
    assert q is not None and q["deadline_ms"] == LIMIT * 1000
    if human_answers:
        ac.emit("submit_group_answer", {"text": f"人間の回答{n}", "compose_time_ms": 500})
        assert wait_ev(ac, "group_answer_accepted", 1) is not None
    early = []
    rv = None
    while time.time() - t0 < LIMIT + 2:
        for pkt in jc.get_received():
            _buf.setdefault(id(jc), []).append(
                (pkt["name"], pkt["args"][0] if pkt["args"] else {}))
        for i, (name, arg) in enumerate(_buf.get(id(jc), [])):
            if name == "group_reveal":
                rv = arg
                del _buf[id(jc)][i]
                break
            early.append(name)
        if rv:
            break
        time.sleep(0.02)
    elapsed = time.time() - t0
    wait_ev(jc, "group_turn_complete", 2)
    return rv, elapsed, early


rv1, el1, early1 = timed_turn(1)
check("受け入れ条件: AIが即答でも表示は制限時間の終了時刻 (±0.3秒)",
      rv1 is not None and LIMIT - 0.05 <= el1 <= LIMIT + 0.3)
check("締切前に判定者へ回答・途中経過が送られない",
      "group_answer" not in early1 and "group_reveal" not in early1)
check("全員分 (人間1 + AI2) が一斉に表示", rv1 and len(rv1["answers"]) == 3)
check("時間切れなし", rv1 and all(a["text"] != "（時間切れ）" for a in rv1["answers"]))
closed = wait_ev(ac, "group_turn_closed", 2)
check("回答者にも締切が届く (時間切れではない)",
      closed is not None and closed["timed_out"] is False)

rv2, el2, _ = timed_turn(2, human_answers=False)
mine2 = next(a for a in rv2["answers"] if a["alias"] == ans_alias)
check("未提出の人間は（時間切れ）", mine2["text"] == "（時間切れ）")
closed2 = wait_ev(ac, "group_turn_closed", 2)
check("回答者に時間切れが伝わる", closed2 is not None and closed2["timed_out"] is True)
ac.emit("submit_group_answer", {"text": "遅れた回答", "compose_time_ms": 500})
check("締切後の回答は group_answer_late", wait_ev(ac, "group_answer_late", 2) is not None)

room17["p_ai_timeout"] = 1.0   # このターンだけAIに必ず時間切れを起こさせる
rv3, _, _ = timed_turn(3)
ai_texts3 = [a["text"] for a in rv3["answers"] if a["alias"] != ans_alias]
check("P_AI_TIMEOUT でAIも同じ（時間切れ）表示",
      ai_texts3 == ["（時間切れ）", "（時間切れ）"])
room17["p_ai_timeout"] = 0.0

# 締切前の次の質問は受け付けない
jc.emit("submit_group_question", {"text": "一斉質問4", "compose_time_ms": 1000})
wait_ev(ac, "group_question", 2)
ac.emit("submit_group_answer", {"text": "人間の回答4", "compose_time_ms": 500})
time.sleep(0.2)
jc.emit("submit_group_question", {"text": "割り込み質問", "compose_time_ms": 1000})
time.sleep(0.2)
check("締切前は全員回答済みでも次の質問に進めない", room17["turn"] == 4)
wait_ev(jc, "group_reveal", LIMIT + 2)
wait_ev(jc, "group_turn_complete", 2)
rv5, _, _ = timed_turn(5)
tc5 = room17["closed_turn"] == 5
check("5ターン完走", tc5 and rv5 is not None)

jc.emit("submit_group_judgement",
        {"labels": {a: "human" for a in st["t1" if jc is t1 else "t2"]["aliases"]}})
rj17 = wait_ev(jc, "group_result", 3)
g17 = db_row("SELECT * FROM games WHERE game_id=?", (rj17["game_id"],))
check("games.reveal_mode='timed_reveal'", g17["reveal_mode"] == "timed_reveal")
check("games.turn_time_limit 記録", g17["turn_time_limit"] == LIMIT)
check("games.p_ai_timeout 記録", g17["p_ai_timeout"] == 0.0)
check("一斉表示では遅延モデルを使わない (delay_model_version なし)",
      g17["delay_model_version"] is None)
a17 = db_rows("SELECT * FROM messages WHERE game_id=? AND kind='answer'",
              (rj17["game_id"],))
check("回答は 5ターン × 3人 = 15件", len(a17) == 15)
check("messages.timed_out が全回答に 0/1 で入る",
      all(m["timed_out"] in (0, 1) for m in a17))
check("時間切れ3件 (人間1 + AI強制2)", sum(m["timed_out"] for m in a17) == 3)
check("timeout_forced=1 はAIの2件だけ",
      sum(m["timeout_forced"] for m in a17) == 2
      and all(m["speaker_id"] != "p_" + ans_alias
              for m in a17 if m["timeout_forced"]))
check("時間切れの char_count は0",
      all(m["char_count"] == 0 for m in a17 if m["timed_out"]))
check("一斉表示では displayed_delay_ms を入れない",
      all(m["displayed_delay_ms"] is None for m in a17))
check("遅れた回答は保存されない",
      all(m["content"] != "遅れた回答" for m in a17))
t1.disconnect(); t2.disconnect()
check("従来のパネル戦は reveal_mode='as_ready'",
      db_row("SELECT reveal_mode FROM games WHERE game_id=?",
             (rj["game_id"],))["reveal_mode"] == "as_ready")
check("1対1は reveal_mode='as_ready'、チャットは 'chat_round'",
      g5["game_id"] and db_row("SELECT reveal_mode FROM games WHERE game_id=?",
                               (gid5,))["reveal_mode"] == "as_ready"
      and db_row("SELECT reveal_mode FROM games WHERE game_id=?",
                 (gid,))["reveal_mode"] == "chat_round")

# ============================================================
print("18. 変更3: 同意 (年齢確認・規約・版・Cookie)")
V = app_module.CONSENT_VERSION
hc3 = app.test_client()
r = hc3.post("/consent", json={"age_confirmed": False, "terms_agreed": True,
                               "consent_version": V})
check("年齢未確認では同意できない (400)", r.status_code == 400)
r = hc3.post("/consent", json={"age_confirmed": True, "terms_agreed": False,
                               "consent_version": V})
check("規約に同意しないと同意できない (400)", r.status_code == 400)
r = hc3.post("/consent", json={"age_confirmed": True, "terms_agreed": True,
                               "consent_version": "v0-old"})
check("古い版の画面からの同意は400 (読み直し)", r.status_code == 400)
check("ここまでで同意済みにはならない",
      hc3.get("/consent/status").get_json()["consented"] is False)
r = hc3.post("/consent", json={"age_confirmed": True, "terms_agreed": True,
                               "consent_version": V})
cid3 = r.get_json()["consent_id"]
check("両方チェックで同意できる", r.status_code == 200 and len(cid3) >= 22)
row = db_row("SELECT * FROM consents WHERE consent_id=?", (cid3,))
check("consents に版・本文ハッシュ・年齢・同意を記録",
      row["consent_version"] == V and row["text_hash"] == app_module.CONSENT_TEXT_HASH
      and row["age_confirmed"] == 1 and row["terms_agreed"] == 1
      and row["consented_at"])
st3 = hc3.get("/consent/status").get_json()
check("Cookie で2回目は同意済み (同意画面を出さない)",
      st3["consented"] is True and st3["consent_id"] == cid3)
check("別のブラウザ (Cookieなし) は未同意",
      app.test_client().get("/consent/status").get_json()["consented"] is False)
app_module.CONSENT_VERSION = "v-next"
check("規約の版を上げると同意画面がまた出る",
      hc3.get("/consent/status").get_json()["consented"] is False)
app_module.CONSENT_VERSION = V
n_consents = len(db_rows("SELECT * FROM consents"))
hc3.get("/consent/status")
check("同意画面を省いてもDBの同意行は増えない",
      len(db_rows("SELECT * FROM consents")) == n_consents)
check("規約ページの本文はランディングと同じファイル",
      "個人情報を書き込まないでください" in hc3.get("/").get_data(as_text=True))

# ============================================================
print("19. 変更3: 招待リンク (受け入れ条件: 期限切れ・同意なし・年齢未確認)")
p1 = socketio.test_client(app)
tok19 = host_private(p1, "sakura", "human")
check("/join/<token> が開ける (トークンが埋め込まれる)",
      tok19 in hc3.get("/join/" + tok19).get_data(as_text=True))


def _join_page_invalid(tok):
    """無効なリンクのページ: トークンを埋め込まず、理由 (INVITE_ERROR) を埋め込む。"""
    html = hc3.get("/join/" + tok).get_data(as_text=True)
    return 'const INVITE_TOKEN = "";' in html and 'const INVITE_ERROR = "";' not in html


check("/join/<無効> は理由を表示", _join_page_invalid("xxxx"))
inv_row = db_row("SELECT * FROM invite_tokens WHERE token_hash=?",
                 (app_module._token_hash(tok19),))
check("DBにはトークン本体でなくハッシュだけ",
      inv_row is not None and tok19 not in str(dict(inv_row)))

# (1) 同意なし
x1 = socketio.test_client(app)
x1.emit("join_private", {"token": tok19, "password": "sakura"})
e = wait_for(x1, "private_error", 2)
check("同意なしでは参加できない", e is not None and e.get("need_consent") is True)
x1.emit("join_private", {"token": tok19, "password": "sakura",
                         "consent_id": "fake-id"})
e = wait_for(x1, "private_error", 2)
check("でたらめな同意IDでは参加できない", e is not None and e.get("need_consent") is True)
# (2) 年齢未確認 (年齢チェックなしの同意行があっても通らない)
db.save_consent("no-age-id", V, app_module.CONSENT_TEXT_HASH,
                age_confirmed=False, terms_agreed=True)
x1.emit("join_private", {"token": tok19, "password": "sakura",
                         "consent_id": "no-age-id"})
e = wait_for(x1, "private_error", 2)
check("年齢未確認では参加できない", e is not None and e.get("need_consent") is True)
x1.disconnect()
check("参加できなかったのでゲームは始まっていない", wait_for(p1, "match_found", 0.5) is None)
# (3) 期限切れ
app_module._invites[tok19]["expires_at"] = time.time() - 1
x2 = socketio.test_client(app)
guest_join(x2, tok19, "sakura")
e = wait_for(x2, "private_error", 2)
check("期限切れのトークンでは参加できない", e is not None and "期限" in e["msg"])
check("/join/<期限切れ> も理由を表示", _join_page_invalid(tok19))
# 再発行: 新しいリンクで入れる。古いリンクは無効 (DBに revoked_at)
p1.emit("reissue_invite", {})
tok19b = wait_for(p1, "invite_created", 2)["token"]
check("再発行で新しいトークン", tok19b != tok19)
check("古いトークンは revoked_at が入る",
      db_row("SELECT revoked_at FROM invite_tokens WHERE token_hash=?",
             (app_module._token_hash(tok19),))["revoked_at"] is not None)
guest_join(x2, tok19b, "sakura")
m19 = wait_for(x2, "match_found", 2)
check("再発行したリンクで参加できる", m19 is not None)
gid19 = next(r["game_id"] for r in app_module._rooms.values()
             if x2.eio_sid and r.get("entry_type") == "private"
             and not r.get("saved") and r.get("assignment_mode") == "private_human"
             and r["turn"] == 0)
links = db_rows("SELECT * FROM consent_links WHERE game_id=? ORDER BY role", (gid19,))
check("開始時に consent_links がホスト・ゲストの2行",
      sorted(l["role"] for l in links) == ["guest", "host"]
      and sorted(l["player_id"] for l in links) == ["p_answerer", "p_asker"])
check("consent_links の同意IDは有効な同意",
      all(db.consent_valid(l["consent_id"], V) for l in links))
iv = db_row("SELECT * FROM invite_tokens WHERE token_hash=?",
            (app_module._token_hash(tok19b),))
check("invite_tokens に使用回数とゲームID", iv["use_count"] == 1 and iv["game_id"] == gid19)
p1.disconnect(); x2.disconnect()

# 合言葉の間違い回数の上限
p2 = socketio.test_client(app)
tok_pw = host_private(p2, "momo", "human")
x3 = socketio.test_client(app)
for _ in range(app_module.JOIN_MAX_PW_TRIES):
    guest_join(x3, tok_pw, "ちがう")
    wait_for(x3, "private_error", 2)
guest_join(x3, tok_pw, "momo")
e = wait_for(x3, "private_error", 2)
check("合言葉を上限回数まちがえると正しくても入れない",
      e is not None and "上限" in e["msg"])
p2.disconnect(); x3.disconnect()

# 同意なしではホストも部屋を作れない
p3 = socketio.test_client(app)
p3.emit("create_private", {"password": "aa", "mode": "human"})
e = wait_for(p3, "private_error", 2)
check("同意なしではホストも部屋を作れない", e is not None and e.get("need_consent") is True)
p3.disconnect()

# ============================================================
print("20. 変更3: 待機中の入り直し・入った後の期限切れ")
gh20 = socketio.test_client(app)
ga20 = socketio.test_client(app)
lb20, tok20 = host_group(gh20, "kaki", humans=3, ai_count=0, human_as_ai=0)
guest_join(ga20, tok20, "kaki")
check("ゲストがロビーへ (2/3)", wait_ev(gh20, "group_lobby", 2)["joined"] == 2)
ga20.disconnect()     # 充電切れ
check("抜けるとロビーは 1/3", wait_ev(gh20, "group_lobby", 2)["joined"] == 1)
gh20.emit("reissue_invite", {})
tok20b = wait_ev(gh20, "invite_created", 2)["token"]
ga20b = socketio.test_client(app)
guest_join(ga20b, tok20b, "kaki")
check("新しいリンクで待機中に入り直せる", wait_ev(gh20, "group_lobby", 2)["joined"] == 2)
app_module._invites[tok20b]["expires_at"] = time.time() - 1   # 入った後に期限切れ
gb20 = socketio.test_client(app)
guest_join(gb20, tok20b, "kaki")
check("期限切れ後の新規参加は不可", wait_for(gb20, "private_error", 2) is not None)
gh20.emit("start_group", {"key": lb20["key"]})
s20 = wait_ev(ga20b, "group_started", 3)
check("入った後は期限が切れても追い出されず開始できる", s20 is not None)
room20 = next(r for r in app_module._rooms.values()
              if r.get("group") and not r["saved"] and r["turn"] == 0
              and r["reveal_mode"] == "as_ready")
l20 = db_rows("SELECT * FROM consent_links WHERE game_id=?", (room20["game_id"],))
expected20 = {"p_judge"} | {"p_" + p["alias"] for p in room20["panel"]}
check("グループの consent_links は参加者全員分 (ホスト1 + ゲスト1)",
      len(l20) == 2 and sorted(l["role"] for l in l20) == ["guest", "host"]
      and {l["player_id"] for l in l20} == expected20)
gh20.disconnect(); ga20b.disconnect(); gb20.disconnect()

ex3 = db.build_export()
check("書き出しに consents / consent_links / invite_tokens",
      all(t in ex3 and ex3["summary"]["counts"][t] > 0
          for t in ("consents", "consent_links", "invite_tokens")))
os.remove(_ng_tmp.name)

# ============================================================
print("21. 変更4: 他の回答者の回答の表示・非表示")
PEER_EVENTS = {"group_peer_answers", "group_answer", "group_reveal", "answer"}


def collect(client):
    """これまでに届いた全イベントを (名前, 引数) のリストで返す (バッファも空にする)。"""
    q = _buf.setdefault(id(client), [])
    for pkt in client.get_received():
        q.append((pkt["name"], pkt["args"][0] if pkt["args"] else {}))
    out = list(q)
    q.clear()
    return out


def payload_has(events, needle):
    return any(needle in json.dumps(arg, ensure_ascii=False) for _, arg in events)


# (1) クイック (人間対人間): 回答者には質問以外の発言が一切届かない
q1 = socketio.test_client(app)
q2 = socketio.test_client(app)
q1.emit("join_quick", {"force": "human"})
time.sleep(0.2)
q2.emit("join_quick", {"force": "human"})
mq1 = wait_ev(q1, "match_found", 2)
mq2 = wait_ev(q2, "match_found", 2)
qa, qr = (q1, q2) if mq1["role"] == "asker" else (q2, q1)
ans_events = []
for turn in range(app_module.MAX_TURNS):
    qa.emit("submit_question", {"text": f"クイック質問{turn+1}", "compose_time_ms": 1000})
    assert wait_ev(qr, "question", 2) is not None
    qr.emit("submit_answer", {"text": f"クイック回答MARK{turn+1}", "compose_time_ms": 1000})
    assert wait_ev(qa, "answer", 2) is not None
    ans_events += collect(qr)
qa.emit("submit_judge", {"guess": "human"})
rq = wait_ev(qa, "result", 2)
time.sleep(0.2)
ans_events += collect(qr)
names = {n for n, _ in ans_events}
check("受け入れ条件: クイックの回答者に回答系イベントが1件も届かない",
      not (names & PEER_EVENTS))
check("クイックの回答者に届くイベントは想定内のみ "
      f"({sorted(names)})",
      names <= {"waiting", "match_found", "question", "turn_update", "result",
                "opponent_left"})
check("クイックの回答者への payload に回答文が含まれない",
      not payload_has(ans_events, "クイック回答MARK"))
check("games.answers_visible=0 (クイック)",
      db_row("SELECT answers_visible FROM games WHERE game_id=?",
             (rq["game_id"],))["answers_visible"] == 0)
q1.disconnect(); q2.disconnect()


def panel_game(pw, visible, turns=app_module.MAX_TURNS, **extra):
    """人間回答者2 + AI1 のパネル戦を回し、(判定結果, 回答者ごとの全イベント, alias) を返す。"""
    h = socketio.test_client(app)
    x = socketio.test_client(app)
    y = socketio.test_client(app)
    cfg = dict(humans=3, ai_count=1, human_as_ai=0, roleplay=False, **extra)
    if visible is not None:
        cfg["answers_visible"] = visible
    _, tok = host_group(h, pw, **cfg)
    guest_join(x, tok, pw)
    guest_join(y, tok, pw)
    cs = {"h": h, "x": x, "y": y}
    st = {k: wait_ev(c, "group_started", 3) for k, c in cs.items()}
    jk = next(k for k, s in st.items() if s["role"] == "judge")
    aks = [k for k in cs if k != jk]
    evs = {k: [] for k in aks}
    early_ok = True
    for t in range(turns):
        cs[jk].emit("submit_group_question", {"text": f"P質問{t+1}", "compose_time_ms": 1000})
        for k in aks:
            assert wait_ev(cs[k], "group_question", 3) is not None
        # 1人目だけ回答した時点では、まだ誰にも他人の回答が届いてはいけない
        cs[aks[0]].emit("submit_group_answer",
                        {"text": f"{st[aks[0]]['alias']}のMARK{t+1}", "compose_time_ms": 500})
        time.sleep(0.3)
        for k in aks:
            got = collect(cs[k])
            evs[k] += got
            if any(n == "group_peer_answers" for n, _ in got):
                early_ok = False
        cs[aks[1]].emit("submit_group_answer",
                        {"text": f"{st[aks[1]]['alias']}のMARK{t+1}", "compose_time_ms": 500})
        assert wait_ev(cs[jk], "group_turn_complete", 6) is not None
        time.sleep(0.2)
        for k in aks:
            evs[k] += collect(cs[k])
    res = None
    if turns == app_module.MAX_TURNS:
        cs[jk].emit("submit_group_judgement",
                    {"labels": {a: "human" for a in st[jk]["aliases"]}})
        res = wait_ev(cs[jk], "group_result", 3)
    for c in cs.values():
        c.disconnect()
    return res, evs, {k: st[k]["alias"] for k in aks}, st, early_ok


# (2) パネル戦・既定 (指定なし) = 見せない
res_h, evs_h, al_h, st_h, _ = panel_game("vis21a", None)
check("既定では group_started の answers_visible が False",
      all(s["answers_visible"] is False for s in st_h.values()))
check("見せない: 回答者に回答系イベントが1件も届かない",
      all(not ({n for n, _ in e} & PEER_EVENTS) for e in evs_h.values()))
check("見せない: 回答者への payload に他人の回答文が含まれない",
      all(not payload_has(e, f"{al_h[o]}のMARK")
          for k, e in evs_h.items() for o in al_h if o != k))
check("games.answers_visible=0 (パネル・見せない)",
      db_row("SELECT answers_visible FROM games WHERE game_id=?",
             (res_h["game_id"],))["answers_visible"] == 0)

# (3) 真偽値以外 ("yes" 等) は見せない扱い
_, evs_s, _, st_s, _ = panel_game("vis21b", "yes", turns=1)
check("answers_visible に真偽値以外 → 見せない",
      all(s["answers_visible"] is False for s in st_s.values())
      and all(not any(n == "group_peer_answers" for n, _ in e) for e in evs_s.values()))

# (4) パネル戦・見せる (書けた人から)
res_v, evs_v, al_v, st_v, early_v = panel_game("vis21c", True)
check("見せる: group_started の answers_visible が True",
      all(s["answers_visible"] is True for s in st_v.values()))
check("見せる: ターンが締まる前には届かない", early_v)
peer_ok = True
for k, e in evs_v.items():
    peers = [a for n, a in e if n == "group_peer_answers"]
    if [p["turn"] for p in peers] != list(range(1, app_module.MAX_TURNS + 1)):
        peer_ok = False
        continue
    for p in peers:
        aliases_in = [a["alias"] for a in p["answers"]]
        # 自分は含まず、もう1人の人間 + AI の2件
        if al_v[k] in aliases_in or len(aliases_in) != 2:
            peer_ok = False
check("見せる: 各ターン締め後に自分以外 (人間1 + AI1) の回答が届く", peer_ok)
other = {k: next(o for o in al_v if o != k) for k in al_v}
check("見せる: 他の回答者の回答文が届いている",
      all(payload_has(e, f"{al_v[other[k]]}のMARK") for k, e in evs_v.items()))
check("見せる: 判定者向けの group_answer/group_reveal は回答者に届かない",
      all(not ({n for n, _ in e} & {"group_answer", "group_reveal", "answer"})
          for e in evs_v.values()))
check("games.answers_visible=1 (パネル・見せる)",
      db_row("SELECT answers_visible FROM games WHERE game_id=?",
             (res_v["game_id"],))["answers_visible"] == 1)

# (5) パネル戦・見せる (一斉表示): 締切 (group_turn_closed) の後にだけ届く
_, evs_t, al_t, _, early_t = panel_game("vis21d", True, turns=1,
                                        reveal_mode="timed_reveal",
                                        turn_time_limit=LIMIT)
order_ok = True
for k, e in evs_t.items():
    ns = [n for n, _ in e]
    if "group_peer_answers" not in ns or "group_turn_closed" not in ns \
            or ns.index("group_peer_answers") < ns.index("group_turn_closed"):
        order_ok = False
check("一斉表示+見せる: 締切前には届かず、締切後に届く", early_t and order_ok)

# (6) その他のモードの記録
c21 = socketio.test_client(app)
c21.emit("join_quick", {"force": "ai"})
wait_ev(c21, "match_found", 2)
for t in range(app_module.MAX_TURNS):
    c21.emit("submit_question", {"text": f"AI戦{t+1}", "compose_time_ms": 1000})
    wait_ev(c21, "answer", 5)
c21.emit("submit_judge", {"guess": "ai"})
r21 = wait_ev(c21, "result", 2)
check("games.answers_visible=0 (クイックAI戦)",
      db_row("SELECT answers_visible FROM games WHERE game_id=?",
             (r21["game_id"],))["answers_visible"] == 0)
c21.disconnect()
check("games.answers_visible=1 (チャット戦)",
      db_row("SELECT answers_visible FROM games WHERE game_id=?",
             (gid,))["answers_visible"] == 1)
check("games.answers_visible=0 (1対1プライベート)",
      db_row("SELECT answers_visible FROM games WHERE game_id=?",
             (rp["game_id"],))["answers_visible"] == 0)
sc.post("/judge", json={"guess": "ai"})
srows = db_rows("SELECT answers_visible FROM games WHERE entry_type='single'")
check("games.answers_visible=0 (シングル)",
      len(srows) >= 1 and all(r["answers_visible"] == 0 for r in srows))

# ============================================================
print()
print(f"結果: {PASS} passed / {FAIL} failed")
if os.path.exists("test_game.db"):
    os.remove("test_game.db")
exit(0 if FAIL == 0 else 1)
