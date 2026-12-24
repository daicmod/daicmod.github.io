#!/usr/bin/env python3
"""施設DBの「閉業の扱い」を決める一覧（osm_sqlite.py / check_place.py --stats から import する）。

施設を次の4つに分ける:
  stable  : 普通は閉業しない施設（公園・寺社・学校・駅など）。OSMのまま信用する。
  chain   : 公式サイトの店舗一覧と照合できるチェーン。照合して見つからなければ閉業とみなす。
  defunct : ブランド自体がもう無い（看板替え・撤退済み）。そのままの名前では載せない。
  other   : 上のどれでもない（個人店・医院・ホテルなど）。扱いは別途決める。

判定の順番は defunct → chain → stable → other（チェーンの銀行ATMやガソリンスタンドは
小分類より先にチェーンとして扱う）。分類名は osm_sqlite.py の category/subcategory。

ブランドの表記ゆれは aliases に OSM の brand 値をそのまま並べる（brand:ja → brand の順で
取った値。check_place.py --stats --top 0 のブランド一覧で確認できる）。brand タグが無く名前だけの
店もあるので、取り違えにくいチェーンだけ name_re（name_ja の正規表現）でも拾う。
site は公式サイトのドメイン。店舗検索ページのURL・利用規約・robots.txt は、照合スクリプトを
書くときに個別に確認すること（ここには載せていない）。
"""
from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple

# ============================================================
# 1. 普通は閉業しない施設（category, subcategory）
# ============================================================
STABLE: dict[str, set[str]] = {
    # 寺社・史跡・観光名所（運営主体が個人商店ではないもの）
    "tourism": {
        "temple", "shrine", "place_of_worship", "memorial", "monument",
        "archaeological_site", "ruins", "castle", "viewpoint", "attraction",
        "museum", "information",
    },
    # 公園・広場・屋外の運動場（民間の屋内施設は除く）
    "leisure": {
        "park", "garden", "playground", "pitch", "square", "stadium",
        "zoo", "aquarium", "theme_park",
    },
    # 公共施設・学校
    "public": {
        "school", "kindergarten", "university", "college", "police", "fire_station",
        "townhall", "government", "courthouse", "library", "community_centre",
        "public_building",
    },
    # 鉄道・バス・空港などの交通施設
    "transport": {
        "station", "subway_entrance", "bus_station", "tram_stop", "ferry_terminal",
        "airport", "taxi", "bicycle_parking",
    },
    # 街なかの公共設備（閉業ではなく撤去はありうるが、頻度は低い）
    "daily_life": {
        "toilet", "bench", "shelter", "drinking_water", "waste_basket", "recycling",
    },
    # 郵便・公衆電話（日本郵便・NTTの設備）
    "finance": {"post_office", "post_box", "telephone"},
    # 病院（診療所・歯科は院長の引退などで閉じるので含めない）
    "medical": {"hospital"},
}

# 判断を保留している小分類（stable に入れるか、捨てるか、チェーン照合だけにするか未定）。
# 理由を残しておく。ここに書いたものは other として数える。
UNDECIDED: dict[tuple[str, str], str] = {
    ("daily_life", "vending_machine"): "撤去が多く公式の設置一覧もない。名前なしが大半",
    ("transport", "parking"): "コインパーキングは入れ替わりが多い。チェーン分だけ照合できる",
    ("transport", "bicycle_rental"): "ドコモ・バイクシェア等は GBFS（公開データ）で照合できる",
    ("leisure", "golf_course"): "閉場はまれだが民間",
    ("tourism", "gallery"): "民間の画廊は閉じることがある",
    ("daily_life", "charging_station"): "設置・撤去がそれなりにある",
    ("medical", "social_facility"): "公的なものと民間の事業所が混ざる",
}


# ============================================================
# 2. 公式サイトの店舗一覧と照合できそうなチェーン
# ============================================================
class Chain(NamedTuple):
    key: str            # 照合データのファイル名などに使う識別子
    label: str          # 表示用の正式名
    kind: str           # convenience / food / cafe / drug / super / retail / bank / fuel / ...
    aliases: tuple[str, ...]   # OSM の brand 値（表記ゆれを全部）
    name_re: str | None  # brand が無い店を名前で拾う正規表現（取り違えやすいものは None）
    site: str | None     # 公式サイトのドメイン
    priority: int        # 1 = 店舗数が多く先に対応する / 2 = その次 / 3 = 余裕があれば


def _c(key, label, kind, aliases, name_re=None, site=None, priority=2) -> Chain:
    return Chain(key, label, kind, tuple(aliases), name_re, site, priority)


CHAINS: list[Chain] = [
    # --- コンビニ（入れ替わりが最も多い。最優先） ---
    _c("seven_eleven", "セブン-イレブン", "convenience",
       ["セブン-イレブン", "7 ELEVEN", "7-Eleven", "セブンイレブン"],
       r"^(セブン-?イレブン|7-?eleven)", "sej.co.jp", 1),
    _c("familymart", "ファミリーマート", "convenience",
       ["ファミリーマート", "FamilyMart"], r"^(ファミリー?マート|familymart)", "family.co.jp", 1),
    _c("lawson", "ローソン", "convenience",
       ["ローソン", "LAWSON", "Lawson", "ナチュラルローソン"], r"^(ナチュラル)?(ローソン|lawson)(?!\s?(ストア|store))",
       "lawson.co.jp", 1),
    _c("lawson_store100", "ローソンストア100", "convenience",
       ["ローソンストア100"], r"^(ローソンストアー?|lawson\s?store\s?)100", "lawson.co.jp", 2),
    _c("ministop", "ミニストップ", "convenience",
       ["ミニストップ", "MINISTOP"], r"^(ミニストップ|ministop)", "ministop.co.jp", 1),
    _c("daily_yamazaki", "デイリーヤマザキ", "convenience",
       ["デイリーヤマザキ"], r"^デイリーヤマザキ", None, 2),

    # --- ファストフード・ファミレス・回転寿司 ---
    _c("mcdonalds", "マクドナルド", "food", ["マクドナルド"], r"^マクドナルド", "mcdonalds.co.jp", 1),
    _c("ohsho", "餃子の王将", "food", ["餃子の王将"], r"^餃子の王将", "ohsho.co.jp", 1),
    _c("sukiya", "すき家", "food", ["すき家"], r"^すき家", "sukiya.jp", 1),
    _c("coco_ichibanya", "CoCo壱番屋", "food", ["CoCo壱番屋"], r"^(カレーハウス)?coco壱番屋", "ichibanya.co.jp", 1),
    _c("tenkaippin", "天下一品", "food", ["天下一品"], r"^天下一品", None, 2),
    _c("gusto", "ガスト", "food", ["ガスト"], r"^ガスト", "skylark.co.jp", 2),
    _c("sato", "和食さと", "food", ["和食さと"], r"^和食さと", None, 2),
    _c("nakau", "なか卯", "food", ["なか卯"], r"^なか卯", "nakau.co.jp", 2),
    _c("yoshinoya", "吉野家", "food", ["吉野家"], r"^吉野家", "yoshinoya.com", 2),
    _c("saizeriya", "サイゼリヤ", "food", ["サイゼリヤ"], r"^サイゼリヤ", "saizeriya.co.jp", 2),
    _c("matsuya", "松屋", "food", ["松屋"], None, "matsuyafoods.co.jp", 2),  # 松屋（百貨店）等と紛れる
    _c("kfc", "ケンタッキーフライドチキン", "food", ["ケンタッキーフライドチキン"],
       r"^ケンタッキー", "kfc.co.jp", 2),
    _c("kura_sushi", "くら寿司", "food", ["くら寿司"], r"^(無添)?くら寿司", "kurasushi.co.jp", 2),
    _c("sushiro", "スシロー", "food", ["スシロー"], r"^スシロー", None, 2),
    _c("hamazushi", "はま寿司", "food", ["はま寿司"], r"^はま寿司", None, 2),
    _c("kappa_sushi", "かっぱ寿司", "food", ["かっぱ寿司"], r"^かっぱ寿司", None, 3),
    _c("torikizoku", "鳥貴族", "food", ["鳥貴族"], r"^鳥貴族", "torikizoku.co.jp", 2),
    _c("mos_burger", "モスバーガー", "food", ["モスバーガー"], r"^モスバーガー", "mos.jp", 2),
    _c("hokkahokka_tei", "ほっかほっか亭", "food", ["ほっかほっか亭"], r"^ほっかほっか亭", None, 3),
    _c("hotto_motto", "ほっともっと", "food", ["ほっともっと"], r"^ほっともっと", None, 3),
    _c("mister_donut", "ミスタードーナツ", "food", ["ミスタードーナツ"], r"^ミスタードーナツ",
       "misterdonut.jp", 2),
    _c("marugame", "丸亀製麺", "food", ["丸亀製麺"], r"^丸亀製麺", None, 3),
    _c("yayoiken", "やよい軒", "food", ["やよい軒"], r"^やよい軒", None, 3),
    _c("bikkuri_donkey", "びっくりドンキー", "food", ["びっくりドンキー"], r"^びっくりドンキー", None, 3),
    _c("jolly_pasta", "ジョリーパスタ", "food", ["ジョリーパスタ"], r"^ジョリーパスタ", None, 3),
    _c("rairaitei", "来来亭", "food", ["来来亭"], r"^(ラーメン)?来来亭", None, 3),
    _c("gyukaku", "牛角", "food", ["牛角"], r"^牛角", None, 3),
    _c("royal_host", "ロイヤルホスト", "food", ["ロイヤルホスト"], r"^ロイヤルホスト", None, 3),

    # --- カフェ ---
    _c("starbucks", "スターバックス", "cafe", ["スターバックス"], r"^スターバックス",
       "starbucks.co.jp", 1),
    _c("komeda", "コメダ珈琲店", "cafe", ["コメダ珈琲店"], r"^コメダ珈琲", "komeda.co.jp", 2),
    _c("doutor", "ドトールコーヒー", "cafe", ["ドトール", "ドトールコーヒーショップ"], r"^ドトール",
       "doutor.co.jp", 2),
    _c("tullys", "タリーズコーヒー", "cafe", ["タリーズコーヒー", "Tully's Coffee", "Tully's"],
       r"^(タリーズ|tully['’]?s)", "tullys.co.jp", 2),
    _c("hoshino_coffee", "星乃珈琲店", "cafe", ["星乃珈琲店"], r"^星乃珈琲", None, 3),

    # --- ドラッグストア ---
    _c("sugi", "スギ薬局", "drug", ["スギ薬局"], r"^(スギ薬局|スギドラッグ|ドラッグスギ)", "sugi-net.jp", 1),
    _c("drug_yutaka", "ドラッグユタカ", "drug", ["ドラッグユタカ"], r"^ドラッグユタカ", None, 1),
    _c("kirindo", "キリン堂", "drug", ["キリン堂"], r"^キリン堂", "kirindo.co.jp", 1),
    _c("cocokara", "ココカラファイン", "drug", ["ココカラファイン"], r"^ココカラファイン", None, 2),
    _c("welcia", "ウエルシア薬局", "drug", ["ウエルシア薬局"], r"^ウエルシア", None, 2),
    _c("matsukiyo", "マツモトキヨシ", "drug", ["マツモトキヨシ"], r"^マツモトキヨシ", None, 2),
    _c("tsuruha", "ツルハドラッグ", "drug", ["ツルハドラッグ"], r"^ツルハ", None, 3),
    _c("sundrug", "サンドラッグ", "drug", ["サンドラッグ"], r"^サンドラッグ", None, 3),
    _c("kusuri_aoki", "クスリのアオキ", "drug", ["クスリのアオキ"], r"^クスリのアオキ", None, 3),

    # --- スーパー ---
    _c("gyomu_super", "業務スーパー", "super", ["業務スーパー"], r"^業務スーパー", "gyomusuper.jp", 1),
    _c("fresco", "フレスコ", "super", ["FRESCO", "フレスコ"], r"^(fresco|フレスコ)", None, 1),
    _c("heiwado", "平和堂", "super", ["平和堂"], r"^平和堂(?!薬品)", None, 2),
    _c("life", "ライフ", "super", ["ライフ"], None, None, 2),  # 名前だけでは一般語と紛れる
    _c("izumiya", "イズミヤ", "super", ["イズミヤ"], r"^イズミヤ", None, 3),
    _c("aeon", "イオン", "super", ["イオン"], r"^イオン(?!銀行|シネマ|バイク|リカー)", "aeon.com", 3),
    _c("seiyu", "西友", "super", ["西友"], r"^西友", None, 3),
    _c("seijo_ishii", "成城石井", "super", ["成城石井"], r"^成城石井", None, 3),

    # --- 小売（100均・衣料・家電・書店など） ---
    _c("daiso", "ダイソー", "retail", ["ダイソー"], r"^(ザ・)?ダイソー", None, 1),
    _c("seria", "セリア", "retail", ["セリア"], r"^セリア", None, 2),
    _c("cando", "キャンドゥ", "retail", ["キャンドゥ"], r"^キャンドゥ", None, 3),
    _c("uniqlo", "ユニクロ", "retail", ["ユニクロ"], r"^ユニクロ", "uniqlo.com", 2),
    _c("gu", "ジーユー", "retail", ["ジーユー"], r"^(ジーユー|gu\b)", None, 3),
    _c("shimamura", "しまむら", "retail", ["しまむら"], r"^ファッションセンターしまむら|^しまむら", None, 3),
    _c("muji", "無印良品", "retail", ["無印良品"], r"^無印良品", "muji.com", 3),
    _c("nitori", "ニトリ", "retail", ["ニトリ"], r"^ニトリ", "nitori.co.jp", 3),
    _c("kohnan", "コーナン", "retail", ["コーナン"], r"^コーナン(?!薬局|どうぶつ|動物)", None, 2),
    _c("bookoff", "ブックオフ", "retail", ["ブックオフ"], r"^ブックオフ", None, 2),
    _c("edion", "エディオン", "retail", ["エディオン"], r"^エディオン", None, 2),
    _c("joshin", "ジョーシン", "retail", ["ジョーシン"], r"^ジョーシン", None, 3),
    _c("megane_ichiba", "眼鏡市場", "retail", ["眼鏡市場"], r"^眼鏡市場", None, 3),
    _c("aoyama", "洋服の青山", "retail", ["洋服の青山"], r"^洋服の青山", None, 3),
    _c("tsutaya", "TSUTAYA", "retail", ["TSUTAYA"], r"^tsutaya", None, 3),
    _c("donki", "ドン・キホーテ", "retail", ["ドン・キホーテ"], r"^(mega)?ドン・キホーテ", None, 3),
    _c("liquor_mountain", "リカーマウンテン", "retail", ["リカーマウンテン"], r"^リカーマウンテン", None, 3),

    # --- 携帯ショップ ---
    _c("docomo", "ドコモショップ", "mobile", ["NTTドコモ", "ドコモショップ", "NTT docomo"],
       r"^ドコモショップ", None, 2),
    _c("au", "auショップ", "mobile", ["au"], r"^auショップ|^au style", None, 2),
    _c("softbank", "ソフトバンクショップ", "mobile", ["ソフトバンク", "SoftBank", "ソフトバンクショップ"],
       r"^ソフトバンク", None, 2),

    # --- 銀行（店舗・ATM。統廃合が続いている） ---
    _c("kyoto_bank", "京都銀行", "bank", ["京都銀行"], r"^京都銀行", "kyotobank.co.jp", 1),
    _c("kyoto_chushin", "京都中央信用金庫", "bank", ["京都中央信用金庫"], r"^京都中央信用金庫", None, 1),
    _c("kyoto_shinkin", "京都信用金庫", "bank", ["京都信用金庫"], r"^京都信用金庫", None, 2),
    _c("mufg", "三菱UFJ銀行", "bank", ["三菱UFJ銀行"], r"^三菱ufj銀行", None, 2),
    _c("smbc", "三井住友銀行", "bank", ["三井住友銀行"], r"^三井住友銀行", None, 3),
    _c("mizuho", "みずほ銀行", "bank", ["みずほ銀行"], r"^みずほ銀行", None, 3),
    _c("resona", "りそな銀行", "bank", ["りそな銀行"], r"^りそな銀行", None, 3),
    _c("japan_post_bank", "ゆうちょ銀行", "bank", ["ゆうちょ銀行"], r"^ゆうちょ銀行", None, 3),

    # --- ガソリンスタンド（看板替えが多い。defunct も参照） ---
    _c("eneos", "ENEOS", "fuel", ["ENEOS", "エネオス", "エネオス エネジェット"], r"^(eneos|エネオス)",
       "eneos.co.jp", 1),
    _c("idemitsu", "出光・apollostation", "fuel", ["出光", "IDEMITSU", "アポロステーション"],
       r"^(出光|idemitsu|アポロステーション|apollostation)", None, 2),
    _c("cosmo", "コスモ石油", "fuel", ["コスモ", "COSMO", "コスモ石油"], r"^コスモ石油", None, 2),

    # --- 駐車場・シェアサイクル（公開データや公式一覧がある） ---
    _c("times", "タイムズ", "parking", ["タイムズ", "Times 24th"], r"^タイムズ", None, 1),
    _c("repark", "三井のリパーク", "parking", ["三井のリパーク"], r"^三井のリパーク", None, 2),
    _c("docomo_bikeshare", "ドコモ・バイクシェア", "bikeshare", ["ドコモ・バイクシェア"], None, None, 1),
    _c("hello_cycling", "HELLO CYCLING", "bikeshare", ["ハローサイクリング"], None, None, 1),

    # --- フィットネス・ホテル ---
    _c("anytime", "エニタイムフィットネス", "fitness", ["エニタイムフィットネス"], r"^エニタイムフィットネス",
       None, 3),
    _c("curves", "カーブス", "fitness", ["カーブス"], r"^カーブス", None, 3),
    _c("chocozap", "chocoZAP", "fitness", ["chocoZAP"], r"^chocozap", None, 3),
    _c("toyoko_inn", "東横イン", "hotel", ["東横イン"], r"^東横(イン|inn)", None, 3),
]


# ============================================================
# 3. もう存在しないブランド（看板替え・撤退済み）
# ============================================================
class Defunct(NamedTuple):
    aliases: tuple[str, ...]
    name_re: str | None
    successor: str | None  # 看板替え先のチェーン key（その店舗一覧で現存を確かめられる）
    note: str


DEFUNCT: list[Defunct] = [
    Defunct(("サークルK", "サークルKサンクス", "サンクス", "Circle K", "Sunkus"),
            r"^(サークルk|サンクス(?!\s?・?クリ)|circle ?k|sunkus)", "familymart",
            "2018年までに全店がファミリーマートへ転換"),
    Defunct(("am/pm", "エーエム・ピーエム"), r"^(am/pm|エーエム・?ピーエム)", "familymart",
            "2010年にファミリーマートへ統合"),
    Defunct(("ESSO", "Esso", "エッソ"), r"^(esso|エッソ)", "eneos", "ENEOSブランドへ統一済み"),
    Defunct(("Mobil", "モービル"), r"^(mobil|モービル)", "eneos", "ENEOSブランドへ統一済み"),
    Defunct(("ゼネラル", "General"), r"^ゼネラル石油", "eneos", "ENEOSブランドへ統一済み"),
    Defunct(("JOMO", "ジョモ"), r"^(jomo|ジョモ)", "eneos", "2010年代前半にENEOSへ統一"),
    Defunct(("三菱東京UFJ銀行",), r"^三菱東京ufj銀行", "mufg", "2018年に三菱UFJ銀行へ改称"),
    Defunct(("ジャスコ", "JUSCO"), r"^(ジャスコ|jusco)", "aeon", "2011年にイオンへ改称"),
    Defunct(("サティ", "マイカルサティ"), r"^(マイカル)?サティ(?![ァ-ヶー])", "aeon", "2011年にイオンへ改称"),
    # 以下は看板替えが完了しているか要確認。完了していなければ chain の idemitsu で照合するだけにする
    Defunct(("Shell", "シェル", "昭和シェル", "昭和シェル石油"), r"^(昭和シェル|シェル(石油)?\s|shell\b)", "idemitsu",
            "出光と統合し apollostation へ順次転換（完了時期は要確認）"),
]


# ============================================================
# 判定
# ============================================================

def _norm(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "").strip().lower()


# OSM の表記ゆれを吸収した形（_loose）で消す文字と、並字にする小書きかな。
# 'choco ZAP'・'リカー マウンテン'（空白）、'セブン−イレブン'（NFKC で ASCII にならないダッシュ）、
# 'ウェルシア'（小書きのェ。公式は 'ウエルシア'）を、_norm の形の name_re・aliases に当てるため。
_LOOSE_DROP = dict.fromkeys(map(ord, " \t\u3000-\u2010\u2011\u2012\u2013\u2014\u2015\u2212"))
_LOOSE_SMALL = str.maketrans("ァィゥェォ", "アイウエオ")


def _loose(s: str | None) -> str:
    return _norm(s).translate(_LOOSE_DROP).translate(_LOOSE_SMALL)


def _forms(s: str | None) -> list[str]:
    """照合に使う形（_norm と _loose。同じなら1つ）。空なら []。"""
    n = _norm(s)
    if not n:
        return []
    lo = _loose(s)
    return [n] if lo == n else [n, lo]


_CHAIN_BY_BRAND = {_norm(a): c for c in CHAINS for a in c.aliases}
_CHAIN_BY_BRAND.update({_loose(a): c for c in CHAINS for a in c.aliases if _loose(a) not in _CHAIN_BY_BRAND})
_CHAIN_BY_NAME = [(re.compile(c.name_re), c) for c in CHAINS if c.name_re]
_DEFUNCT_BY_BRAND = {_norm(a): d for d in DEFUNCT for a in d.aliases}
_DEFUNCT_BY_BRAND.update({_loose(a): d for d in DEFUNCT for a in d.aliases
                          if _loose(a) not in _DEFUNCT_BY_BRAND})
_DEFUNCT_BY_NAME = [(re.compile(d.name_re), d) for d in DEFUNCT if d.name_re]


def _by_brand(table: dict, brand: str | None):
    return next((table[f] for f in _forms(brand) if f in table), None)


def match_defunct(name: str | None, brand: str | None) -> Defunct | None:
    d = _by_brand(_DEFUNCT_BY_BRAND, brand)
    if d:
        return d
    forms = _forms(name)
    return next((d for rx, d in _DEFUNCT_BY_NAME if any(rx.search(f) for f in forms)), None)


# 店に付属する設備（専用駐車場・店内のポスト・トイレなど）。名前にチェーン名が入っていても
# 店そのものではないので、名前一致ではチェーン扱いにしない（駐車場・シェアサイクルのチェーンは除く）。
ANCILLARY_SUBS = {
    "parking", "bicycle_parking", "shelter", "vending_machine", "post_box", "toilet",
    "bench", "waste_basket", "recycling", "drinking_water", "telephone",
}
_ANCILLARY_OK_KINDS = {"parking", "bikeshare"}


def match_chain(name: str | None, brand: str | None, subcategory: str | None = None
                ) -> Chain | None:
    """brand の完全一致を優先し、無ければ名前の正規表現で探す。
    subcategory を渡すと、付属設備（ANCILLARY_SUBS）は名前一致の対象から外す。"""
    c = _by_brand(_CHAIN_BY_BRAND, brand)
    if c:
        return c
    forms = _forms(name)
    if not forms:
        return None
    for rx, c in _CHAIN_BY_NAME:
        if any(rx.search(f) for f in forms):
            if subcategory in ANCILLARY_SUBS and c.kind not in _ANCILLARY_OK_KINDS:
                return None
            return c
    return None


def is_stable(category: str, subcategory: str) -> bool:
    return subcategory in STABLE.get(category, ())


def scope_of(category: str, subcategory: str, name: str | None, brand: str | None
             ) -> tuple[str, Chain | Defunct | None]:
    """('defunct'|'chain'|'stable'|'other', 該当したチェーン/旧ブランド)。"""
    d = match_defunct(name, brand)
    if d:
        return "defunct", d
    c = match_chain(name, brand, subcategory)
    if c:
        return "chain", c
    if is_stable(category, subcategory):
        return "stable", None
    return "other", None


def _self_check() -> None:
    keys = [c.key for c in CHAINS]
    dup = {k for k in keys if keys.count(k) > 1}
    assert not dup, f"key の重複: {dup}"
    # 同じエントリ内の大文字小文字違い（LAWSON / Lawson）は正規化で重なってよい
    aliases = [a for e in [*CHAINS, *DEFUNCT] for a in {_norm(x) for x in e.aliases}]
    dup = {a for a in aliases if aliases.count(a) > 1}
    assert not dup, f"alias の重複: {dup}"
    loose = [a for e in [*CHAINS, *DEFUNCT] for a in {_loose(x) for x in e.aliases}]
    dup = {a for a in loose if loose.count(a) > 1}
    assert not dup, f"alias の重複（空白・小書きかなを揃えた形）: {dup}"
    for d in DEFUNCT:
        assert d.successor is None or d.successor in keys, f"successor が CHAINS に無い: {d.successor}"
    for (cat, sub) in UNDECIDED:
        assert not is_stable(cat, sub), f"STABLE と UNDECIDED の両方にある: {cat}/{sub}"


_self_check()
