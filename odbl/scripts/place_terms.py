#!/usr/bin/env python3
"""語句の翻訳表（place_terms_i18n.tsv）で、英語名・中国語名のない施設の名前を組み立てる。osm_sqlite.py が使う。

名前全体が表の語だけで組み立てられるときだけ訳す（漢字の読みや字の変換を推測はしない）:
  - name   固有名。そのまま置き換える（四条 → Shijo / 四条）。
  - suffix 末尾の種別語。{} に残りの部分の訳を入れる（◯◯公園 → {} Park / {}公园）。
  - prefix 先頭の語。同じく {} に残りの訳を入れる（京都市立◯◯ → Kyoto City {} / 京都市立{}）。
  語の並び（四条河原町 → 四条 + 河原町）は、表で訳せる部分の最少個数の並びで区切る。
  並びの中の部分にも suffix / prefix を使う（京都銀行 四条支店 → (京都 + 銀行) + 四条 + 支店）。
  英数字の連なりはそのまま通す。ひらがなだけの部分（さくら保育園 の さくら。5字まで）は読みが決まるのでローマ字にする
  （名前全体がひらがなのときは訳さない）。
  空白は区切りとして読み捨てる。末尾の（…）は中と外を別々に訳して「A (B)」にする。
  中国語の列が空の語（チェーン名など）や、ひらがなの部分を含む名前は、英語名だけを入れる。
  subcategory つきの行は、名前全体の一番外側の suffix / prefix としてだけ使う（内側では分類なしの行だけ）。

中国語だけの字の変換（OpenCC。pip install opencc。無ければ使わない）:
  表で中国語名を組み立てられない名前は、表に無い漢字の部分を OpenCC で日本の字体 → 簡体字に変えて中国語名だけ作る
  （大念寺 → 大念寺、阿為神社 → 阿为神社、◯◯病院 → ◯◯医院）。英語名には使わない（漢字の読みは推測しない）。
  表の語は変換より優先する（変換した部分は字数に比べて重く数える）。「ヶ」は省き「ノ」は「之」（市バスの公式訳と同じ）。

GTFS の停留所名の訳（gtfs_dirs）: 各フィードの translations.txt にある停留所名の英語・中国語（簡体字）を、
  表に無い固有名として足す（表の語が優先）。事業者の公式の訳で、地名・目印の施設名が多い。
  GTFS は再配布に制約があるので、表（リポジトリに入り、ODbL のサイトにも載る）には写さず、ビルドのときに data/ から読む。

試すとき:
    python scripts/place_terms.py 四条河原町 京都市立四条中学校 京都銀行四条支店:bank
"""
from __future__ import annotations

import csv
import os
import re
import sys
import unicodedata
from functools import lru_cache

TERMS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "place_terms_i18n.tsv")

_ASCII = re.compile(r"[A-Za-z0-9][A-Za-z0-9&'.\-]*")
_SPACE = re.compile(r"\s+")
_PAREN = re.compile(r"(.+?)\s*\((.+)\)")  # NFKC で（）は () になる
_JAPANESE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff々〆ヶ]")
# 寺社の分類で、名前全体が固有名（地名として載っている 南禅寺 など）に当たったときは訳さない。
# 地名の表記（Nanzenji）は寺社の表記（Nanzen-ji Temple）と違うため。主な寺社は place_names_i18n.tsv にある。
_RELIGIOUS_SUBS = {"temple", "shrine", "place_of_worship"}
_RELIGIOUS_ENDS = ("寺", "院", "堂", "宮", "庵", "社")
# 中国語の訳がない部分の印。最後まで残ったら中国語名は空にする
_NO_ZH = "\x00"
# 英語の訳がない部分（字の変換で中国語だけ作った部分）の印
_NO_EN = "\x01"
_KANJI = r"[\u3400-\u9fff\uf900-\ufaff々〆]"
_KANJI_RUN = re.compile(f"{_KANJI}+(?:[ヶケノ]{_KANJI}+)*")  # 鹿ヶ谷・山ノ内 も一続きの漢字の名前として扱う
_HIRAGANA = re.compile(r"[\u3041-\u3096ー]{2,}")
# 種別が二重になった訳（◯◯天神 + 宮 → "... Shrine-gu Shrine"、神明神社社務所 → "... Shrine Shrine Office"）は捨てる
_DOUBLE_KIND = re.compile(r"\b(Shrine|Temple)\b.*\b\1\b")


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).strip()


class Terms:
    """place_terms_i18n.tsv を読んだもの。translate(name_ja, subcategory) → (en, zh) か None。"""

    def __init__(self, path: str = TERMS_PATH, gtfs_dirs: list[str] | None = None):
        self.names: dict[str, tuple[str, str]] = {}
        self.gtfs_names = 0  # GTFS の停留所名から足した固有名の数
        # (ja, subcategory の集合（空なら分類を問わない）, en の型, zh の型)。長い語・分類つきを先に
        self.suffixes: list[tuple[str, frozenset[str], str, str]] = []
        self.prefixes: list[tuple[str, frozenset[str], str, str]] = []
        if not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                line = line.rstrip("\r\n")
                if not line.strip() or line.startswith("#"):
                    continue
                cols = line.split("\t")
                if len(cols) != 5:
                    raise ValueError(f"{path}:{n}: 列は kind, ja, subcategory, en, zh の 5 つ")
                kind, ja, sub, en, zh = (c.strip() for c in cols)
                ja = _norm(ja)
                subs = frozenset(s.strip() for s in sub.split(",") if s.strip())
                if kind == "name":
                    if subs:
                        raise ValueError(f"{path}:{n}: name に subcategory は書けない")
                    self.names.setdefault(ja, (en, zh or _NO_ZH))
                elif kind in ("suffix", "prefix"):
                    if "{}" not in en or "{}" not in zh:
                        raise ValueError(f"{path}:{n}: {kind} の en / zh には {{}} が要る")
                    (self.suffixes if kind == "suffix" else self.prefixes).append((ja, subs, en, zh))
                else:
                    raise ValueError(f"{path}:{n}: kind は name / suffix / prefix")
        for lst in (self.suffixes, self.prefixes):
            lst.sort(key=lambda e: (-len(e[0]), not e[1]))
        for ja, (en, zh) in load_gtfs_stop_names(gtfs_dirs or []).items():
            if ja not in self.names:
                self.names[ja] = (en, zh or _NO_ZH)
                self.gtfs_names += 1
        self._max_name = max((len(k) for k in self.names), default=0)

    def __len__(self) -> int:
        return len(self.names) + len(self.suffixes) + len(self.prefixes)

    # ---- 組み立て ----

    def _affixed(self, s: str, sub: str | None, cc: bool = False) -> tuple[str, str] | None:
        """s を (suffix か prefix) + 残り として訳す。sub が None のときは分類なしの行だけ使う。"""
        def usable(subs: frozenset[str]) -> bool:
            return not subs if sub is None else (not subs or sub in subs)

        for ja, subs, en_t, zh_t in self.suffixes:
            if len(s) > len(ja) and s.endswith(ja) and usable(subs):
                # 「{}-ji Temple」のように本体に直接つく型は、本体が固有名だけのときに限る（神宮 + 寺 を避ける）
                body = self._seq(s[:-len(ja)], en_t.startswith("{}-"), cc)
                if body and not _DOUBLE_KIND.search((r := _fill(en_t, zh_t, body))[0]):
                    return r
        for ja, subs, en_t, zh_t in self.prefixes:
            if len(s) > len(ja) and s.startswith(ja) and usable(subs):
                body = self._seq(s[len(ja):], False, cc)
                if body:
                    return _fill(en_t, zh_t, body)
        return None

    @lru_cache(maxsize=200_000)
    def _unit(self, s: str, names_only: bool = False, cc: bool = False) -> tuple[str, str] | None:
        """並びの一つの部分として訳す（固有名・英数字・内側の suffix / prefix）。"""
        if s in self.names:
            return self.names[s]
        if names_only:
            return (s, s) if s.isascii() and s.isdigit() else None  # 西院 + 3 + 丁目
        if _ASCII.fullmatch(s):
            return s, s
        # ひらがなの部分（5字まで）。長いものは句になっている（とまぜそばのお + 店）ことが多いので使わない
        if _HIRAGANA.fullmatch(s) and len(s) <= 5 and (rm := romanize(s)):
            return rm, _NO_ZH
        if (r := self._bare(s)) is not None:
            return r
        return self._affixed(s, None, cc)

    def _bare(self, s: str) -> tuple[str, str] | None:
        """種別語だけの部分（京都府立 + 大学 の 大学）。英語が「{} 語」の形の分類なしの suffix だけ
        （「{}-ji Temple」「Site of {}」のように本体が要る型は使わない）。"""
        for ja, subs, en_t, zh_t in self.suffixes:
            if ja == s and not subs and en_t.startswith("{} "):
                return en_t[3:], zh_t.replace("{}", "")
        return None

    @lru_cache(maxsize=200_000)
    def _seq(self, s: str, names_only: bool = False, cc: bool = False) -> tuple[str, str] | None:
        """部分の並びとして訳す。部分の数が最少になる区切りを使う（同数なら先頭の部分が長い方）。
        cc なら、表で訳せない漢字の一続きを字の変換で中国語だけの部分にしてよい（1字 10 部分分の重さ）。"""
        parts = [p for p in _SPACE.split(s) if p]
        if not parts:
            return None
        ens, zhs = [], []
        for p in parts:
            r = self._seq_one(p, names_only, cc)
            if r is None:
                return None
            ens.append(r[0])
            zhs.append(r[1])
        return " ".join(ens), _join_zh(zhs)

    def _seq_one(self, s: str, names_only: bool, cc: bool = False) -> tuple[str, str] | None:
        n = len(s)
        # best[i] = s[i:] を訳す (部分の数, en の並び, zh の並び)
        best: list[tuple[int, list[str], list[str]] | None] = [None] * (n + 1)
        best[n] = (0, [], [])
        for i in range(n - 1, -1, -1):
            for j in range(n, i, -1):  # 長い部分から
                if best[j] is None:
                    continue
                cand = best[j][0] + 1
                if cc and not names_only and _KANJI_RUN.fullmatch(s[i:j]):
                    cost = best[j][0] + 10 * (j - i)
                    if (best[i] is None or cost < best[i][0]) and (zh := to_simplified(s[i:j])):
                        best[i] = (cost, [_NO_EN] + best[j][1], [zh] + best[j][2])
                if best[i] is not None and best[i][0] <= cand:
                    continue
                # ひらがなの部分は、前後にひらがなが続かない一続きのものだけ（長い句を二つに割らない）
                if (_is_hira(s[i]) and i > 0 and _is_hira(s[i - 1])) or \
                        (_is_hira(s[j - 1]) and j < n and _is_hira(s[j])):
                    continue
                # 他の字に続くひらがなが助詞「の」で始まる・終わるのは、語の切れ目を誤っている（祇園 + のもりた）
                if (i, j) != (0, n) and ((_is_hira(s[i]) and s[i] == "の") or (_is_hira(s[j - 1]) and s[j - 1] == "の")) \
                        and _HIRAGANA.fullmatch(s[i:j]):
                    continue
                r = self._unit(s[i:j], names_only, cc)
                if r:
                    best[i] = (cand, [r[0]] + best[j][1], [r[1]] + best[j][2])
        if best[0] is None:
            return None
        return " ".join(best[0][1]), _join_zh(best[0][2])

    def translate(self, name_ja: str, subcategory: str = "") -> tuple[str, str] | None:
        """(英語名, 中国語名)。中国語名は訳せない部分があれば空。名前全体を組み立てられなければ None。"""
        return self._translate_full(name_ja, subcategory, False)

    def translate_zh(self, name_ja: str, subcategory: str = "") -> str:
        """中国語名だけ。表で組み立てられない漢字の部分は OpenCC で簡体字に変える。作れなければ空。"""
        if to_simplified("京") is None:
            return ""
        r = self._translate_full(name_ja, subcategory, True)
        return r[1] if r else ""

    def _translate_full(self, name_ja: str, subcategory: str, cc: bool) -> tuple[str, str] | None:
        s = _norm(name_ja)
        if (m := _PAREN.fullmatch(s)) and m.group(1).strip():
            # A（B）は A と B を別々に訳して「A (B)」にする（京都大学（医学部））
            a = self._translate_full(m.group(1), subcategory, cc)
            b = self._translate_full(m.group(2), "", cc)
            if a is None or b is None:
                return None
            return f"{a[0]} ({b[0]})", (f"{a[1]}（{b[1]}）" if a[1] and b[1] else "")
        r = self._translate(s, subcategory, cc)
        if r is None:
            return None
        en, zh = r
        if _NO_EN in en:
            en = ""
        elif _DOUBLE_KIND.search(en) or _repeats_latin(s, en):
            if not cc:
                return None
            en = ""
        return en, "" if _NO_ZH in zh else zh

    def _translate(self, s: str, subcategory: str, cc: bool = False) -> tuple[str, str] | None:
        if not s:
            return None
        if not _JAPANESE.search(s):
            return None  # 英字だけの名前はそのまま読める
        if _HIRAGANA.fullmatch(_SPACE.sub("", s)):
            return None  # ひらがなだけの名前（店名など）は語の切れ目が分からず、ローマ字にしても読みにくい
        if s in self.names:
            # 寺社の英語は地名の表記と違うので訳さない（中国語は同じ字なのでそのまま使える）
            if subcategory in _RELIGIOUS_SUBS and s.endswith(_RELIGIOUS_ENDS) and not cc:
                return None
            return self.names[s]
        return self._bare(s) or self._affixed(s, subcategory, cc) or self._seq(s, False, cc)


_KANA_ROMAJI = {
    "きゃ": "kya", "きゅ": "kyu", "きょ": "kyo", "しゃ": "sha", "しゅ": "shu", "しょ": "sho",
    "ちゃ": "cha", "ちゅ": "chu", "ちょ": "cho", "にゃ": "nya", "にゅ": "nyu", "にょ": "nyo",
    "ひゃ": "hya", "ひゅ": "hyu", "ひょ": "hyo", "みゃ": "mya", "みゅ": "myu", "みょ": "myo",
    "りゃ": "rya", "りゅ": "ryu", "りょ": "ryo", "ぎゃ": "gya", "ぎゅ": "gyu", "ぎょ": "gyo",
    "じゃ": "ja", "じゅ": "ju", "じょ": "jo", "びゃ": "bya", "びゅ": "byu", "びょ": "byo",
    "ぴゃ": "pya", "ぴゅ": "pyu", "ぴょ": "pyo",
}
for _row, _cons in (("あいうえお", ""), ("かきくけこ", "k"), ("さしすせそ", "s"), ("たちつてと", "t"),
                    ("なにぬねの", "n"), ("はひふへほ", "h"), ("まみむめも", "m"), ("らりるれろ", "r"),
                    ("がぎぐげご", "g"), ("ざじずぜぞ", "z"), ("だぢづでど", "d"), ("ばびぶべぼ", "b"),
                    ("ぱぴぷぺぽ", "p")):
    for _k, _v in zip(_row, "aiueo"):
        _KANA_ROMAJI.setdefault(_k, _cons + _v)
_KANA_ROMAJI.update({"し": "shi", "ち": "chi", "つ": "tsu", "ふ": "fu", "じ": "ji", "ぢ": "ji", "づ": "zu",
                     "や": "ya", "ゆ": "yu", "よ": "yo", "わ": "wa", "を": "o", "ゐ": "i", "ゑ": "e",
                     "ぁ": "a", "ぃ": "i", "ぅ": "u", "ぇ": "e", "ぉ": "o", "ゔ": "vu"})


def romanize(kana: str) -> str:
    """ひらがな → 長音記号なしのヘボン式（先頭を大文字）。おう・うう・おお は o・u・o に縮める。読めない字があれば空。"""
    out: list[str] = []
    i, n = 0, len(kana)
    double = False
    while i < n:
        c = kana[i]
        if c == "っ":
            double = True
            i += 1
            continue
        if c == "ん":
            nxt = _KANA_ROMAJI.get(kana[i + 1], "") if i + 1 < n else ""
            out.append("n'" if nxt[:1] in ("a", "i", "u", "e", "o", "y") else "n")
            i += 1
            continue
        if c == "ー":
            i += 1
            continue
        syl = _KANA_ROMAJI.get(kana[i:i + 2]) or _KANA_ROMAJI.get(c)
        if not syl:
            return ""
        i += 2 if kana[i:i + 2] in _KANA_ROMAJI else 1
        if double:
            syl = ("t" if syl.startswith("ch") else syl[0]) + syl
            double = False
        out.append(syl)
    s = "".join(out)
    s = re.sub(r"ou|oo", "o", s)
    s = s.replace("uu", "u")
    return s[:1].upper() + s[1:]


# OpenCC の出力の直し。jp2t（日本の字体 → 繁体字）が旧字・異体字に寄せすぎて t2s で戻らない字と、
# 表示できない端末の多い拡張漢字を、中国本土の通常の字にする。駅は中国語では「站」（驿 は宿駅の意味）。
# 2026-12 に施設DBの名前の全漢字を変換して確かめた結果から。
_CC_FIX = str.maketrans({
    "ヶ": "", "ケ": "", "ノ": "之", "髙": "高", "嵜": "崎", "﨑": "崎",
    "郞": "郎", "鄕": "乡", "衞": "卫", "硏": "研", "晄": "晃", "餠": "饼", "竝": "并", "槇": "槙",
    "澁": "涩", "緖": "绪", "愼": "慎", "㭴": "樫", "筿": "筱", "萠": "萌", "槪": "概", "倂": "并",
    "襃": "褒", "敍": "叙", "鑛": "矿", "鬭": "斗", "擧": "举", "𫓴": "鉾", "𥐟": "礒", "𩾇": "鯱",
    "𫄙": "纠", "䉤": "籔", "䌷": "紬", "辨": "弁", "豫": "予", "驿": "站",
    # jp2t が変えない日本の字体
    "戸": "户", "呉": "吴", "娯": "娱", "舗": "铺", "隣": "邻", "隷": "隶", "冨": "富",
})
_cc_converters: list | None = None


def to_simplified(text: str) -> str | None:
    """日本の字体の漢字 → 簡体字（OpenCC の jp2t → t2s）。OpenCC が無ければ None。"""
    global _cc_converters
    if _cc_converters is None:
        try:
            import opencc
            _cc_converters = [opencc.OpenCC("jp2t"), opencc.OpenCC("t2s")]
        except Exception:  # noqa: BLE001  入っていない・設定が読めない
            _cc_converters = []
    if not _cc_converters:
        return None
    jp2t, t2s = _cc_converters
    return t2s.convert(jp2t.convert(text)).translate(_CC_FIX)


_GTFS_ZH = ("zh-Hans", "zh-CN", "zh-cn", "zh")  # 簡体字だけ（繁体字は混ぜない）


def load_gtfs_stop_names(dirs: list[str]) -> dict[str, tuple[str, str]]:
    """GTFS の translations.txt の停留所名 → {停留所名（NFKC）: (英語, 中国語〔簡体字。無ければ空〕)}。
    英語の無い名前は使わない。record_id で指す行は stops.txt で名前に直す。同じ名前で訳が割れたら先のフィードの訳。"""
    out: dict[str, tuple[str, str]] = {}
    for d in dirs:
        tpath, spath = os.path.join(d, "translations.txt"), os.path.join(d, "stops.txt")
        if not os.path.isfile(tpath):
            continue
        id_name: dict[str, str] = {}
        if os.path.isfile(spath):
            with open(spath, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    id_name[(row.get("stop_id") or "").strip()] = (row.get("stop_name") or "").strip()
        langs: dict[str, dict[str, str]] = {}
        with open(tpath, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("table_name") != "stops" or row.get("field_name") != "stop_name":
                    continue
                rid = (row.get("record_id") or "").strip()
                name = id_name.get(rid, "") if rid else (row.get("field_value") or "").strip()
                text = (row.get("translation") or "").strip()
                if name and text:
                    langs.setdefault(_norm(name), {}).setdefault((row.get("language") or "").strip(), text)
        for name, tr in langs.items():
            en = tr.get("en", "")
            if not en or _JAPANESE.search(en) or name in out:
                continue
            zh = next((tr[k] for k in _GTFS_ZH if tr.get(k)), "")
            zh = unicodedata.normalize("NFKC", zh).replace("(", "（").replace(")", "）")  # ＪＲ → JR。括弧は全角のまま
            if "(" not in name:
                # 名前に無い補足（嵐山 → 岚山（渡月桥北诘）、二条城前 → Nijojo-mae (Nijo-jo Castle)）は外す
                en = re.sub(r"\s*\(.*?\)", "", en).strip()
                zh = re.sub(r"（.*?）", "", zh).strip()
            # かなや英字の残る中国語（Pulse Plaza前、Fureai之里）は使わない
            out[name] = (en, "" if re.search(r"[\u3040-\u30ffA-Za-z]", zh) else zh)
    return out


def _is_hira(c: str) -> bool:
    return "\u3041" <= c <= "\u3096" or c == "ー"


def _repeats_latin(name: str, en: str) -> bool:
    """名前に英字で書いてある語を、日本語の部分の訳がもう一度繰り返している（英日併記の名前）。
    例: Hostel Ginkakujiホステル銀閣寺 → Hostel Ginkakuji Hostel Ginkakuji"""
    latin = {w.lower() for w in re.findall(r"[A-Za-z]{4,}", name)}
    if not latin:
        return False
    seen: set[str] = set()
    for w in re.findall(r"[A-Za-z]{4,}", en):
        w = w.lower()
        if w in seen and w in latin:
            return True
        seen.add(w)
    return False


def _join_zh(parts: list[str]) -> str:
    """中国語は詰めて並べる。ただし英数字どうしが隣り合うところは空白を残す（Yamaha YSP宇治）。"""
    out = ""
    for p in parts:
        if out and p and out[-1].isascii() and out[-1].isalnum() and p[0].isascii() and p[0].isalnum():
            out += " "
        out += p
    return out


def _fill(en_t: str, zh_t: str, body: tuple[str, str]) -> tuple[str, str]:
    en = en_t.replace("{}", body[0])
    return _SPACE.sub(" ", en).strip(), zh_t.replace("{}", body[1])


def apply(records: list[dict], terms: Terms, zh: bool = False) -> dict:
    """英語名（zh なら中国語名も）が空の施設に、組み立てた名前を入れる。既にある値は変えない。
    中国語名は、表で組み立てられなければ OpenCC の字の変換でも作る（translate_zh）。
    戻り値: {"en": 入れた英語名の数, "zh": 入れた中国語名の数, "zh_cc": そのうち字の変換を使った数,
             "target": 英語名が空だった数, "examples": [...], "zh_examples": [...]}"""
    st = {"en": 0, "zh": 0, "zh_cc": 0, "target": 0, "examples": [], "zh_examples": []}
    for r in records:
        need_en = not r.get("name_en")
        need_zh = zh and not r.get("name_zh")
        if not (need_en or need_zh) or not r.get("name_ja"):
            continue
        st["target"] += need_en
        sub = r.get("subcategory") or ""
        t = terms.translate(r["name_ja"], sub) or ("", "")
        if need_en and t[0]:
            r["name_en"] = t[0]
            st["en"] += 1
            st["examples"].append(f"{r['name_ja']} → {t[0]}")
        if need_zh:
            z = t[1]
            if not z and (z := terms.translate_zh(r["name_ja"], sub)):
                st["zh_cc"] += 1
                st["zh_examples"].append(f"{r['name_ja']} → {z}")
            if z:
                r["name_zh"] = z
                st["zh"] += 1
    for k in ("examples", "zh_examples"):  # ログ用に全体から均等に抜く
        ex = st[k]
        st[k] = ex[::max(1, len(ex) // 30)][:30]
    return st


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import city_config  # 試すときも osm_sqlite.py と同じく GTFS の停留所名を足す
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # data/ はリポジトリのルートから探す
    terms = Terms(gtfs_dirs=city_config.latest_feed_dirs())
    for arg in sys.argv[1:]:
        name, _, sub = arg.partition(":")
        r = terms.translate(name, sub)
        zh = (r[1] if r else "") or terms.translate_zh(name, sub)
        print(f"{arg}\t{r[0] if r and r[0] else '-'}\t{zh or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
