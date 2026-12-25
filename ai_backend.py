# -*- coding: utf-8 -*-
"""
ai_backend.py ― AI応答の差し替えポイント + プロンプトのバージョン管理。

変更点(アップグレード版):
  1. プロンプトを「バージョン」として登録制にした (決定D7)。
       v0 = 素のGemini(システムプロンプトなし)。検出されやすさのベースライン。
       v1 = 従来のペルソナプロンプト。
     どのゲームでどの版を使ったかは games.prompt_version に必ず記録される。
     改訂するときは既存の版を書き換えず、v2, v3... と新しい版を足すこと
     (書き換えると過去データとの対応が壊れる)。
  2. 簡易レート制限を追加。無料枠のRPM制限(概ね15RPM=4秒に1回)への保険として、
     Gemini呼び出しの間隔を最低 MIN_CALL_INTERVAL_S 空ける。
     失敗時は1回だけリトライし、それでもだめならダミー応答に落ちる。

使い方:
  1. pip install google-genai
  2. https://aistudio.google.com/apikey でAPIキーを取得
  3. export GEMINI_API_KEY="あなたのキー"
  APIキーが無い/失敗した場合は自動でダミー応答にフォールバック。
"""

import os
import random
import threading
import time

import prompt_store

# 使うモデル名。app.py 側はこの値を参照して記録する(値の二重管理をしない)。
MODEL_NAME = "gemini-3.5-flash"

# ============================================================
# プロンプトの版登録簿 (決定D7)
#   本文は prompts.txt (外部ファイル) に置き、ここでは読み込むだけにした。
#   本文をリポジトリに載せずに運用するため (Render の Secret Files 等から供給)。
#   ファイルが無い場合は起動時に失敗させる。黙ってフォールバックすると
#   「意図しない版でデータを取ってしまう」ため。
#   改訂は「追加」で行い、過去の版は残すこと (書き換えると過去データとの対応が壊れる)。
#     v0 = 本文が空 = システムプロンプトなし (素のモデル)。ベースライン。
# ============================================================
PROMPT_VERSIONS = prompt_store.load()

# 版ごとの本文ハッシュ (SHA-256 先頭12桁)。
# 本文がリポジトリ外にあるため、「v3 と記録されたゲームが同じ本文だったか」を
# 後から検証できるようにこれをログに残す。
PROMPT_HASHES = {k: prompt_store.digest(v) for k, v in PROMPT_VERSIONS.items()}

# いま使う版。実験フェーズごとにここを切り替える(ゲーム内では固定される: 決定D8)。
DEFAULT_PROMPT_VERSION = os.environ.get("GAME_PROMPT_VERSION", "v3")

# ============================================================
# グループ(プライベート)のホストが選べる「レベル」の並び。
#   PROMPT_VERSIONS に登録済みの版のうち、プレイヤーに見せる版だけを順序付きで選ぶ。
#   PROMPT_VERSIONS は研究記録の全履歴であり、必ずしも全版が「難易度の階段」を
#   なしているとは限らないため、レベルメニューとは分離して管理する。
#   クイックマッチ/シングルは相手の正体を手がかりにさせないため対象外で、
#   常に DEFAULT_PROMPT_VERSION を使う(レベル選択はグループのみ)。
#   v2, v3... を追加するときはここにも追記すること。
GROUP_LEVEL_VERSIONS = ["v0", "v1", "v2", "v3"]

# 配役モード(遊びモード)用のプロンプトテンプレート。
# 研究の主線(v0, v1, ...)とは別系統として "rp-v1" の版名で記録される。
ROLEPLAY_PROMPT_VERSION = "rp-v1"
# 必要な版がファイルに揃っているか起動時に検証する。
_required = set(GROUP_LEVEL_VERSIONS) | {DEFAULT_PROMPT_VERSION, ROLEPLAY_PROMPT_VERSION}
_missing = sorted(_required - set(PROMPT_VERSIONS))
if _missing:
    raise RuntimeError(
        f"プロンプトファイルに必要な版がありません: {_missing} "
        f"(読み込み元: {prompt_store.resolve_path()})"
    )

ROLEPLAY_TEMPLATE = PROMPT_VERSIONS[ROLEPLAY_PROMPT_VERSION]
if ROLEPLAY_TEMPLATE is None:
    raise RuntimeError("配役モードのテンプレート rp-v1 が空です")

print("[prompt_store] 読み込み元:", prompt_store.resolve_path())
print("[prompt_store] 版:", {k: PROMPT_HASHES[k] for k in sorted(PROMPT_VERSIONS)})

# ダミー応答(APIキーが無い/失敗したときのフォールバック)
_DUMMY_REPLIES = [
    "うーん、考えたことなかったな。なんでそんなこと聞くの?",
    "あー、それね。まあ普通かな。",
    "え、急にどうした(笑)",
    "わからん。てきとうに答えていい?",
    "それ難しい質問だね。んー、たぶんそう思う。",
    "あんまり覚えてないけど、好きだった気がする。",
]

# --- レート制限 (無料枠RPMへの保険) ---
MIN_CALL_INTERVAL_S = 4.5
_rate_lock = threading.Lock()
_last_call_at = 0.0

# クライアントは一度だけ作って使い回す
_client = None


def _get_client():
    global _client
    if _client is None:
        from google import genai
        # APIキーは環境変数 GEMINI_API_KEY から自動で読まれる
        _client = genai.Client()
    return _client


def _wait_for_rate_limit():
    """直前の呼び出しから MIN_CALL_INTERVAL_S 空くまで待つ(プロセス内)。"""
    global _last_call_at
    with _rate_lock:
        now = time.monotonic()
        wait = MIN_CALL_INTERVAL_S - (now - _last_call_at)
        if wait > 0:
            time.sleep(wait)
        _last_call_at = time.monotonic()


# 生成結果の状態 (messages.generation_error / games.exclusion_reason に記録する)
GEN_OK = None
GEN_SAFETY_BLOCK = "safety_block"   # Gemini のセーフティで止められた (本文は表示しない)
GEN_API_FALLBACK = "api_fallback"   # API失敗でダミー応答に切り替えた
GEN_NO_API_KEY = "no_api_key"       # APIキーなし(ローカル/テスト)でダミー応答

# セーフティ系の終了理由 (finish_reason)。RECITATION 等はセーフティではないので含めない
_SAFETY_FINISH_REASONS = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII",
                          "IMAGE_SAFETY"}


class SafetyBlocked(Exception):
    """Gemini の応答がセーフティでブロックされた。リトライしない。"""


def _enum_name(v):
    return getattr(v, "name", None) or (str(v).split(".")[-1] if v else None)


def _check_safety(response):
    """prompt_feedback.block_reason か候補の finish_reason でブロックを判定する。"""
    fb = getattr(response, "prompt_feedback", None)
    if fb is not None and getattr(fb, "block_reason", None):
        raise SafetyBlocked(f"block_reason={_enum_name(fb.block_reason)}")
    cands = getattr(response, "candidates", None) or []
    if not cands:
        raise SafetyBlocked("no_candidates")
    reason = _enum_name(getattr(cands[0], "finish_reason", None))
    if reason in _SAFETY_FINISH_REASONS:
        raise SafetyBlocked(f"finish_reason={reason}")


def _get_gemini_reply(history, system_prompt):
    """Geminiを使って応答を生成する (新SDK)。"""
    from google.genai import types

    client = _get_client()

    # history: [{"role": "questioner"/"ai", "text": "..."}] を Gemini形式に変換
    contents = []
    for turn in history:
        role = "user" if turn["role"] == "questioner" else "model"
        contents.append(
            types.Content(role=role, parts=[types.Part(text=turn["text"])])
        )

    config = None
    if system_prompt:  # v0(None)のときは config 自体を付けない = 素のGemini
        config = types.GenerateContentConfig(system_instruction=system_prompt)

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=config,
    )
    _check_safety(response)
    return response.text.strip()


def generate_reply(history, prompt_version=None, persona=None):
    """互換用: 本文だけを返す。新しいコードは generate_reply_result を使うこと。"""
    return generate_reply_result(history, prompt_version, persona)[0]


def generate_reply_result(history, prompt_version=None, persona=None):
    """
    会話履歴を受け取り、(AI(回答者)の次の発言, 生成状態) を返す。
    生成状態は GEN_OK(None) / GEN_SAFETY_BLOCK / GEN_API_FALLBACK / GEN_NO_API_KEY。
    セーフティブロック時の本文は "" (呼び出し側で表示しないこと)。
    ダミー応答の本文は普通の発言に見えるまま返す (プレイヤーに正体が漏れないように)。

    history の形式:
      [{"role": "questioner", "text": "好きな食べ物は?"},
       {"role": "ai",         "text": "ラーメンかな"},
       {"role": "questioner", "text": "なんで?"}]

    prompt_version: PROMPT_VERSIONS のキー。省略時は DEFAULT_PROMPT_VERSION。
    persona: 配役モードの役柄。指定時は ROLEPLAY_TEMPLATE を使う。
    """
    if persona:
        system_prompt = ROLEPLAY_TEMPLATE.format(persona=persona)
    else:
        version = prompt_version or DEFAULT_PROMPT_VERSION
        system_prompt = PROMPT_VERSIONS.get(version)

    if os.environ.get("GEMINI_API_KEY"):
        for attempt in (1, 2):  # 1回だけリトライ
            try:
                _wait_for_rate_limit()
                return _get_gemini_reply(history, system_prompt), GEN_OK
            except SafetyBlocked as e:
                # 同じ入力で再試行しても止められるだけなのでリトライしない
                print(f"[ai_backend] セーフティでブロック: {e}")
                return "", GEN_SAFETY_BLOCK
            except Exception as e:
                print(f"[ai_backend] Gemini呼び出し失敗(試行{attempt}): {e}")
                if attempt == 1:
                    time.sleep(2.0)  # 少し置いて再試行(429対策の簡易版)
        print("[ai_backend] リトライも失敗、ダミーに切替")
        return random.choice(_DUMMY_REPLIES), GEN_API_FALLBACK
    return random.choice(_DUMMY_REPLIES), GEN_NO_API_KEY
