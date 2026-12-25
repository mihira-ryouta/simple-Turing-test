# -*- coding: utf-8 -*-
"""
ng_store.py ― 入力フィルタ(NGワード)の辞書を外部ファイルから読み込み、照合する。

目的:
  ゲーム中に相手(人間/AI)へ不快な文面が届かないようにする。
  辞書本文はリポジトリに載せない(prompt_store.py と同じ方式。Render では Secret Files)。

置き場所(この順に探し、最初に見つかったものを使う):
  1. 環境変数 NG_WORDS_FILE で指定されたパス (指定されたのに無ければエラー)
  2. ./ng_words.txt
  3. /etc/secrets/ng_words.txt
  見つからなければ起動時に FileNotFoundError (黙って辞書なしで動かさない)。

ファイル形式 (見出しで2種類に分ける。最初の見出しより前は無視=コメント欄):

    === [word] ===
    ばか

    === [sentence] ===
    しね.{0,4}(よ|や)

  [word]     … 単語。正規化した入力の「部分文字列」として含まれていれば一致。
               表記ゆれ(全角/半角・カタカナ/ひらがな・空白や記号の挿入)を吸収する。
               辞書側の語も同じ正規化をかけてから比べる。
  [sentence] … 文のパターン(Python 正規表現)。正規化した入力全体に search する。
               単語だけでは誤検出が多い表現を、前後の文脈つきで書くためのもの。
               パターン側は NFKC・小文字化・カタカナ→ひらがな だけをかける
               (記号を消すと正規表現が壊れるため)。入力側は空白・記号が消えている
               前提で書くこと。
  空行と "#" で始まる行は無視する。

正規化 (normalize):
  NFKC → 小文字化 → カタカナ→ひらがな → 文字(L*)と数字(N*)以外を除去
  ※長音「ー」は Lm なので残る。

研究上の注意:
  辞書がリポジトリ外にあるため、読み込んだファイルの SHA-256 を NgDict.hash として持ち、
  起動ログと games.ng_dict_hash / blocked_inputs.ng_dict_hash に記録する。
"""

import hashlib
import os
import re
import unicodedata

_HEADER_RE = re.compile(r"^\s*===\s*\[(?P<name>[^\]]+)\]\s*===\s*$")
_SECTIONS = ("word", "sentence")

_DEFAULT_CANDIDATES = (
    "ng_words.txt",
    "/etc/secrets/ng_words.txt",
)


def resolve_path():
    """使用する辞書ファイルのパスを返す。見つからなければ None。"""
    env_path = os.environ.get("NG_WORDS_FILE")
    if env_path:
        # 明示指定されたのに無い場合は候補探索に落とさない(取り違え防止)
        return env_path if os.path.isfile(env_path) else None
    for cand in _DEFAULT_CANDIDATES:
        if os.path.isfile(cand):
            return cand
    return None


def _kata_to_hira(s):
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in s)


def normalize(text):
    """照合用の正規化。NFKC → 小文字 → カタカナ→ひらがな → 文字・数字以外を除去。"""
    s = unicodedata.normalize("NFKC", text or "").lower()
    s = _kata_to_hira(s)
    return "".join(c for c in s if unicodedata.category(c)[0] in ("L", "N"))


def normalize_pattern(p):
    """正規表現パターン側の正規化 (記号は残す)。"""
    return _kata_to_hira(unicodedata.normalize("NFKC", p).lower())


def parse(text):
    """辞書ファイルの文字列を {"word": [...], "sentence": [compiled, ...]} にする。"""
    out = {"word": [], "sentence": []}
    current = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        m = _HEADER_RE.match(raw)
        if m:
            current = m.group("name").strip()
            if current not in _SECTIONS:
                raise ValueError(f"NG辞書の見出しが不正です(行{lineno}): {current}")
            continue
        line = raw.strip()
        if current is None or not line or line.startswith("#"):
            continue
        if current == "word":
            w = normalize(line)
            if w:
                out["word"].append(w)
        else:
            try:
                out["sentence"].append(re.compile(normalize_pattern(line)))
            except re.error as e:
                raise ValueError(f"NG辞書の正規表現が不正です(行{lineno}): {e}")
    return out


class NgDict:
    def __init__(self, text, path=None):
        self.path = path
        self.entries = parse(text)
        self.hash = hashlib.sha256(text.encode("utf-8")).hexdigest()

    def match(self, text):
        """一致すれば 'word' / 'sentence'、なければ None。一致した語そのものは返さない。"""
        n = normalize(text)
        if not n:
            return None
        if any(w in n for w in self.entries["word"]):
            return "word"
        if any(p.search(n) for p in self.entries["sentence"]):
            return "sentence"
        return None


def load(path=None):
    path = path or resolve_path()
    if not path:
        raise FileNotFoundError(
            "NG辞書ファイルが見つかりません。NG_WORDS_FILE を設定するか、"
            "./ng_words.txt または /etc/secrets/ng_words.txt を置いてください。"
        )
    with open(path, encoding="utf-8") as f:
        d = NgDict(f.read(), path=path)
    if not d.entries["word"] and not d.entries["sentence"]:
        raise ValueError(f"NG辞書に項目が1つもありません: {path}")
    return d
