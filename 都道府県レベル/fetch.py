"""47都道府県のホームページから「意見募集中」のパブリックコメントを集めて data.json に保存する。

県ごとにページの作りがバラバラなので、次のやり方で共通に読み取る:
  1. prefectures.json に書いた「パブコメ一覧ページ」を開く
  2. 「令和8年度」「募集中」などの一覧ページへのリンクがあれば、1〜2段奥まで開く
  3. 案件らしいリンクを開き、本文の「募集期間」「締切」などから締切日を読み取る
  4. 締切がまだ来ていないものだけを「募集中」として一覧にする

一度開いた案件ページは data.json に覚えておき、毎日すべてを開き直さないようにする。

使い方:  python fetch.py            （47都道府県すべて）
         python fetch.py 東京都 大阪府   （一部の県だけ試す）
"""
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).parent
DATA_FILE = HERE / "data.json"
PREF_FILE = HERE / "prefectures.json"
KEYWORDS_FILE = HERE.parent / "keywords.json"   # 注目テーマは国版と共通の表を使う

JST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Accept-Language": "ja,en;q=0.8"}

MAX_DEPTH = 2        # 一覧ページから何段奥まで「一覧の一覧」をたどるか
MAX_HUBS = 8         # 1つの県でたどる一覧ページの数の上限
MAX_CASES = 80       # 1つの県で新しく開く案件ページの数の上限
WAIT = 0.5           # 同じ県のサイトに続けてアクセスするときの間隔（秒）
RECHECK_DAYS = 3     # 締切が読み取れなかったページを何日ごとに見直すか
RECHECK_OPEN_DAYS = 7   # 締切がわかっている募集中の案件を、期間の変更がないか何日ごとに見直すか
KEEP_DAYS = 90       # 締切から何日たった記録を捨てるか
DEBUG = os.environ.get("DEBUG")   # DEBUG=1 で、どのページを見て何と判断したかを表示する


def now_jst():
    return datetime.now(JST)


# ---------- ページの取得 ----------

_insecure = ssl.create_default_context()
_insecure.check_hostname = False
_insecure.verify_mode = ssl.CERT_NONE


def fetch(url):
    """ページを開いて (最終的なURL, 文字列) を返す。証明書の設定が古い県のサイトにも対応する。"""
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        res = urllib.request.urlopen(req, timeout=40)
    except urllib.error.URLError as e:
        if "CERTIFICATE" not in str(e):
            raise
        res = urllib.request.urlopen(req, timeout=40, context=_insecure)
    body = res.read()
    ctype = res.headers.get("Content-Type", "")
    if "html" not in ctype and ctype:
        return res.geturl(), ""
    m = re.search(r"charset=([\w-]+)", ctype) or re.search(rb'charset=["\']?([\w-]+)', body[:4000])
    enc = m.group(1) if m else "utf-8"
    enc = enc.decode() if isinstance(enc, bytes) else enc
    if enc.lower() in ("shift_jis", "sjis", "x-sjis", "shift-jis"):
        enc = "cp932"
    try:
        return res.geturl(), body.decode(enc)
    except (UnicodeDecodeError, LookupError):
        return res.geturl(), body.decode("utf-8", "replace")


# ---------- ページの読み取り（メニューや足元の部分は読み飛ばす） ----------

SKIP_TAGS = {"script", "style", "header", "footer", "nav", "aside", "noscript", "select"}
SKIP_CLASS = re.compile(r"^(g?nav(i|igation)?|header|footer|sidebar|side_?(menu|nav|column|area|box|contents?)|l?menu"
                        r"|breadcrumbs?|pankuzu|topic_?path|banner|sns|share|skip)([-_].*)?$", re.I)
NEVER_SKIP = {"html", "body", "main", "article"}
BLOCK_TAGS = {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "td", "th", "table", "section", "article"}
VOID_TAGS = {"br", "img", "hr", "input", "meta", "link", "area", "base", "col", "embed", "source", "wbr"}


class PageReader(HTMLParser):
    def __init__(self, lenient=False):
        super().__init__(convert_charrefs=True)
        self.lenient = lenient  # True なら script/style だけ読み飛ばす
        self.in_main = 0        # <main> や <article> の中にいるか
        self.skip = []          # 読み飛ばし中のタグ [タグ名, 入れ子の深さ]
        self.text = []
        self.links = []         # (href, 文字)
        self.link_heads = []    # 各リンクの直前の太字（見出しより後のもの）と見出し（h2〜h4）
        self.head = self.strong = ""
        self._head_buf = self._strong_buf = None
        self.rows = []          # 表の各行 {"cells": [...], "links": [(href, 文字)]}
        self.row = None
        self.cell = None
        self.cur_link = None
        self.title = ""
        self.h1 = ""
        self.base = ""          # <base href="…">（リンクの住所の基準。大阪市などが使っている）
        self._in = None

    def handle_starttag(self, tag, attrs):
        if tag == "base" and not self.base:
            self.base = dict(attrs).get("href") or ""
        if tag in VOID_TAGS:
            if tag == "br" and not self.skip:
                self.text.append("\n")
            return
        if self.skip:
            if tag == self.skip[0][0]:
                self.skip[0][1] += 1
            return
        a = dict(attrs)
        tokens = (a.get("class") or "").split() + [a.get("id") or ""]
        if tag in ("main", "article"):
            self.in_main += 1
        if self.lenient:
            skip = tag in ("script", "style", "noscript", "select")
        elif tag in ("header", "footer"):
            skip = not self.in_main
        else:
            skip = tag in SKIP_TAGS or (tag not in NEVER_SKIP and any(t and SKIP_CLASS.match(t) for t in tokens))
        if skip:
            self.skip = [[tag, 1]]
            return
        if tag in BLOCK_TAGS:
            self.text.append("\n")
        if tag == "a" and a.get("href"):
            self.cur_link = [a["href"], ""]
        if tag == "tr":
            self.row = {"cells": [], "links": []}
        if tag in ("td", "th") and self.row is not None:
            self.cell = ""
        if tag in ("title", "h1"):
            self._in = tag
        if tag in ("h2", "h3", "h4"):
            self._head_buf = ""
        if tag == "strong":
            self._strong_buf = ""

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[0][0]:
                self.skip[0][1] -= 1
                if self.skip[0][1] == 0:
                    self.skip = []
            return
        if tag in ("main", "article") and self.in_main:
            self.in_main -= 1
        if tag == "a" and self.cur_link:
            self.links.append((self.cur_link[0], squash(self.cur_link[1])))
            self.link_heads.append([s for s in (self.strong, self.head) if s])
            if self.row is not None:
                self.row["links"].append(self.links[-1])
            self.cur_link = None
        if tag in ("td", "th") and self.row is not None and self.cell is not None:
            self.row["cells"].append(squash(self.cell))
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag in ("h2", "h3", "h4") and self._head_buf is not None:
            self.head = squash(self._head_buf)
            self.strong = ""
            self._head_buf = None
        if tag == "strong" and self._strong_buf is not None:
            self.strong = squash(self._strong_buf)
            self._strong_buf = None
        if tag in BLOCK_TAGS:
            self.text.append("\n")
        if tag == self._in:
            self._in = None

    def handle_data(self, data):
        if self._in == "title":
            self.title += data
        if self.skip:
            return
        if self._in == "h1":
            self.h1 += data
        if self._head_buf is not None:
            self._head_buf += data
        if self._strong_buf is not None:
            self._strong_buf += data
        self.text.append(data)
        if self.cell is not None:
            self.cell += data
        if self.cur_link is not None:
            self.cur_link[1] += data


def squash(s):
    return re.sub(r"\s+", " ", s or "").strip()


def read_page(page_html, lenient=False):
    r = PageReader(lenient)
    try:
        r.feed(page_html)
    except Exception:
        pass
    if not lenient and len(squash("".join(r.text))) < 300:
        return read_page(page_html, lenient=True)   # 読み飛ばしすぎたときはやり直す
    text = unicodedata.normalize("NFKC", "".join(r.text))
    text = re.sub(r"[ \t　]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    rows = [{"cells": [unicodedata.normalize("NFKC", c) for c in row["cells"]], "links": row["links"]}
            for row in r.rows]
    return {"title": squash(r.title), "h1": squash(r.h1), "text": text, "links": r.links, "link_heads": r.link_heads,
            "rows": rows, "base": r.base}


def link_base(page, page_url):
    """リンクの住所を組み立てるときの基準。ページに <base> があればそちらを使う（ブラウザと同じ）。"""
    return urllib.parse.urljoin(page_url, page["base"]) if page.get("base") else page_url


# ---------- 日付の読み取り ----------

ERA = {"令和": 2018, "R": 2018, "平成": 1988, "H": 1988}
# 「2026年(令和8年)12月10日」「令和8年(2026年)12月10日」のように、年のあとにもう一方の年がカッコ書きで入ることがある（藤沢市）
D_ERA = re.compile(r"(令和|平成|R|H)\s*(\d{1,2}|元)\s*[年.．/]\s*(?:[(（]\s*20\d\d\s*年?\s*[)）]\s*)?(\d{1,2})\s*[月.．/]\s*(\d{1,2})\s*日?")
D_WEST = re.compile(r"(20\d\d)\s*[年/.\-]\s*(?:[(（]\s*(?:令和|平成|R|H)\s*(?:\d{1,2}|元)\s*年?\s*[)）]\s*)?(\d{1,2})\s*[月/.\-]\s*(\d{1,2})\s*日?")
# 「令和8年11月11日から同年12月11日まで」の「同年12月11日」は、年のない日付として前の年を使う
D_MD = re.compile(r"(?<![\d/.])(?<!(?<!同)年)(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def find_dates(text, today):
    """文中の日付を (位置, 終わりの位置, date) の並びで返す。年がない日付は前後から年を補う。"""
    found = []
    for m in D_ERA.finditer(text):
        n = 1 if m.group(2) == "元" else int(m.group(2))
        found.append((m.start(), m.end(), ERA[m.group(1)] + n, int(m.group(3)), int(m.group(4))))
    for m in D_WEST.finditer(text):
        found.append((m.start(), m.end(), int(m.group(1)), int(m.group(2)), int(m.group(3))))
    taken = [(s, e) for s, e, *_ in found]
    for m in D_MD.finditer(text):
        if any(s <= m.start() < e for s, e in taken):
            continue
        found.append((m.start(), m.end(), None, int(m.group(1)), int(m.group(2))))
    found.sort()
    years = [(s, y) for s, e, y, mo, d in found if y]
    # ページのどこにも年が書かれておらず、今年の年も出てこないなら、年のない日付は信用しない
    this_year = str(today.year) in text or f"令和{today.year - 2018}" in text
    out, last_year = [], None
    for s, e, y, mo, d in found:
        if y is None and not years and not this_year:
            continue
        if y is None:
            # 年が書かれていない日付は、前（なければ後ろ）に書かれた年を使う
            after = next((yy for ss, yy in years if ss > s), None)
            y = last_year or after or today.year
            if not (last_year or after) and (datetime(y, mo, 1).date() - today).days < -180:
                y += 1
        try:
            dt = datetime(y, mo, d).date()
        except ValueError:
            continue
        last_year = y
        out.append((s, e, dt))
    return out


PERIOD_WORDS = re.compile(
    r"(意見(の)?(募集|提出|受付|公募)期間|募集期間|提出期間|受付期間|公募期間|実施期間|応募期間|意見募集期限"
    r"|提出期限|募集期限|受付期限|提出締切|締切日?|締め切り|〆切"
    r"|(募集|提出|受付|受け付け)(する|できる|る)期間)")
RANGE_SEP = re.compile(r"^[\s()（）月火水木金土日曜祝・\d:時分]*(から|~|〜|～|－|-|―|ー|–|—)")
MAX_SPAN = 120   # 募集期間がこれより長いものは、パブコメではない（計画期間など）とみなす


def find_period(text, today):
    """本文から (募集開始日, 締切日, 見つけた位置) を読み取る。読み取れなければ (None, None, None)。"""
    ds = find_dates(text, today)

    def ok(start, end):
        return not start or 0 <= (end - start).days <= MAX_SPAN

    for m in PERIOD_WORDS.finditer(text):
        near = [d for s, _, d in ds if m.end() <= s < m.end() + 160]
        if not near:
            continue
        if len(near) >= 2:
            start, end = min(near[:2]), max(near[:2])
        else:
            start, end = None, near[0]
        if ok(start, end):
            return (start, end, m.start())
    # 「○月○日～○月○日」の形がどこかにあればそれを使う
    for (s1, e1, d1), (s2, e2, d2) in zip(ds, ds[1:]):
        if RANGE_SEP.match(text[e1:s2]) and s2 - e1 < 20 and d1 <= d2 and ok(d1, d2):
            return (d1, d2, s1)
    return (None, None, None)


PUBCOME = re.compile(r"パブリック・?コメント|パブコメ|意見(の)?(募集|公募|提出|を募集)|ご?御?意見を(募集|お寄せ|伺)"
                     r"|(県|道|都|府|市|区|町|村)民(の|から)?(御|ご)?意見|意見提出手続|意見公募|いけん")
NOT_PUBCOME = re.compile(r"終了|修了|締め切りました|結果|補助金|助成金|プロポーザル|募金|セミナー|奨学生|入寮|研修|広告(主|掲載|枠|募集|の募集)|有料広告|バナー広告"
                         r"|ネーミングライツ|公聴会|職員|講座|教室|参加者|出店|協力店|受講|説明会|支援事業")

# ページの名前にこれがあれば、募集はもう終わっている
ENDED = re.compile(r"実施結果|募集結果|意見募集の結果|募集(期間)?は終了|募集を終了|受付を終了|締め切りました")

def looks_like_pubcome(link_text, page, pos):
    """意見募集（パブコメ）のページらしいかどうか。"""
    head = " ".join([link_text, page.get("h1", ""), page.get("title", "")])
    if NOT_PUBCOME.search(link_text) or NOT_PUBCOME.search(page.get("h1", "")):
        return False
    if ENDED.search(page.get("title", "")):
        return False    # ページ名が「〜の実施結果」など、募集が終わって結果を載せているページ
        # （本文で判定すると、募集中のページにある「過去の結果」へのリンクまで拾ってしまうので使わない）
    around = page["text"][max(0, pos - 400): pos + 400] if pos is not None else ""
    return bool(PUBCOME.search(head) or PUBCOME.search(around))


# ---------- リンクの見分け方 ----------

NG_LINK = re.compile(
    r"結果|制度の概要|流れ|Q\s*&\s*A|とは|問い?合わ?せ|サイトマップ|ホーム|トップページ|アクセシビリティ|プライバシー"
    r"|指定管理|事業者(の)?募集|委員(の)?募集|職員(の)?(採用|募集)|採用試験|入札|アンケート|イベント|前へ|次へ|戻る|PDF|キロバイト|KB\)|過去"
    r"|平成|終了|済|ご意見・|ご意見箱|提言|県政ポスト|予告|予定|実施しなかった|閲覧場所|実施せず|反映状況|提出状況"
    # 「意見に対する市の考え方」は結果のページ。「民泊の規制に対する考え方」のような案件名は飛ばさない（藤沢市）
    r"|(意見|コメント)[^、。]{0,12}考え方|(市|県|区|町|村|都|府|道)の考え方")
# 「パブリックコメント手続要綱」のような手続きの決まりのページは飛ばす。
# ただし「〜指導要綱の一部改正について」のように、要綱そのものが意見募集の案件になっているものは飛ばさない（大阪市の旅館業など）
RULE_DOC = re.compile(r"要綱|要領")
RULE_CASE = re.compile(r"改正|改定|制定|廃止|[(（]案[)）]|案について|について")
# 「意見を受け付けている案件（予定を含む）」のような、募集中の一覧へのリンクは「予定」があっても飛ばさない（大阪市）
OPEN_LIST = re.compile(r"募集中|受け?付け?ている|受付中")
HUB_LINK = re.compile(r"募集中|募集している|実施中|現在|今年度|実施状況|実施案件|案件一覧|(意見|コメント|募集|案件).*一覧|一覧.*(意見|コメント)")
# 「（8年度）」のように令和を省いた書き方もある（鹿児島市）
YEAR_LINK = re.compile(r"(令和\s*(\d+|元)|(?<=\()(\d{1,2}|元)|20\d\d)\s*年度")
CASE_LINK = re.compile(r"案|計画|条例|規則|規制|考え方|方針|ビジョン|プラン|戦略|指針|構想|評価書|基準|意見|募集|改正|改定|見直し|について|コメント")
# ページ名がこうなっていれば、1件の案件ではなく「案件の一覧ページ」（川口市の「〜意見募集 案件一覧」など）
LIST_PAGE = re.compile(r"案件一覧|一覧\s*$|実施状況")   # 「実施状況」は案件のリンクが並ぶ一覧（牛久市・墨田区・水戸市）
FILE_EXT = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|zip|csv|jpg|png)(\?|#|$)", re.I)
# 案件名は見出しや太字で書かれ、リンクの文字は「担当課ホームページ」（新宿区）「詳細はこちらをご覧ください。」（葛飾区）
# だけ、という一覧
GENERIC_LINK = re.compile(r"[\s>▶►→・※]*(((担当|所管)(課|部署|部局)の?)?(ホームページ|ページ|サイト|HP)|(詳細|詳しく|くわしく)(情報)?|こちら)"
                          r"(は|を|へ|から)?(こちら)?(を|から)?(ご覧ください|ご確認ください)?[\s。]*")


def base_domain(host):
    parts = host.split(".")
    return ".".join(parts[-4:] if host.endswith(".lg.jp") else parts[-3:])


def current_years(today):
    """いまの年度（4月始まり）を「令和◯年度」と西暦で。4〜5月は前の年度も含める。"""
    fy = today.year if today.month >= 4 else today.year - 1
    fys = [fy, fy - 1] if today.month in (4, 5) else [fy]
    return fys


def is_current_year_link(text, today):
    """「令和6年度」のように過ぎた年度だけが書かれたリンク（過去の実施状況など）は飛ばす。
    これからの年度（新宿区の「〜計画（令和9年度〜令和11年度）（素案）」など）は飛ばさない。"""
    years = [2018 + (1 if m.group(1) == "元" else int(m.group(1)))
             for m in re.finditer(r"(?:令和\s*|(?<=\())(\d{1,2}|元)\s*年度", text)]
    years += [int(m.group(1)) for m in re.finditer(r"(20\d\d)\s*年度", text)]
    return not years or max(years) >= min(current_years(today))


SECTION_NG = re.compile(r"案|計画|条例|規則|方針|ビジョン|プラン|戦略|指針|構想|評価書|基準|改正|改定|見直し")


def is_section_link(text):
    """「パブリックコメント」「意見公募（パブリックコメント）」のような、パブコメの入口（案件名ではない）リンクか。"""
    return len(text) <= 25 and bool(PUBCOME.search(text)) and not SECTION_NG.search(text)


def classify_links(page, page_url, today):
    """ページのリンクを「一覧ページ」と「案件ページ」に分ける。"""
    host = base_domain(urllib.parse.urlparse(page_url).hostname or "")
    hubs, cases, seen = [], [], set()
    base = link_base(page, page_url)
    heads = page.get("link_heads") or []
    head_cases = {}     # 見出しを案件名にした案件の住所 → cases の何番目か
    for n, (href, text) in enumerate(page["links"]):
        text = unicodedata.normalize("NFKC", text)
        from_head = False
        if GENERIC_LINK.fullmatch(text) and n < len(heads):
            for h in heads[n]:
                h = unicodedata.normalize("NFKC", h)
                if len(h) >= 8 and (CASE_LINK.search(h) or HUB_LINK.search(h) or PUBCOME.search(h)):
                    text, from_head = h, True
                    break
        if href.startswith(("mailto:", "tel:", "javascript:", "#")) or len(text) < 5:
            continue
        url = urllib.parse.urljoin(base, html.unescape(href)).split("#")[0]
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https") or base_domain(u.hostname or "") != host:
            continue
        if FILE_EXT.search(u.path) or url.rstrip("/") == page_url.rstrip("/"):
            continue
        if not is_current_year_link(text, today):
            continue
        if NG_LINK.search(text) and not (YEAR_LINK.search(text) and re.search(r"実施(予定|状況)", text)
                                         and not re.search(r"結果|終了", text)) and not OPEN_LIST.search(text):
            continue
        if RULE_DOC.search(text) and not RULE_CASE.search(text):
            continue
        if url in seen:
            # 1つのページで2つの案件を募集しているとき（新宿区の民泊と旅館業）は、題名をつなげる
            if from_head and url in head_cases and text not in cases[head_cases[url]][1]:
                i = head_cases[url]
                cases[i] = (url, cases[i][1] + "・" + text)
            continue
        seen.add(url)
        if HUB_LINK.search(text) or (YEAR_LINK.search(text) and not re.search(r"案|について", text)) or is_section_link(text):
            hubs.append((url, text))
        elif CASE_LINK.search(text):
            cases.append((url, text))
            if from_head:
                head_cases[url] = len(cases) - 1
    return hubs, cases


def row_items(page, page_url, today):
    """一覧表の各行に募集期間が書いてあれば、案件ページを開かずにそのまま読み取る。
    戻り値: [(住所, 題名, 開始日, 締切日)]"""
    out = []
    for row in page.get("rows", []):
        cells = [c for c in row["cells"] if c]
        if len(cells) < 2:
            continue
        start, end, _ = find_period(" ".join(cells), today)
        if not end:
            # 「公表日」「提出期限」のように別々のマスに書かれている表（京都府など）
            ds = sorted(d for c in cells for _, _, d in find_dates(c, today))
            if len(ds) >= 2 and (ds[-1] - ds[0]).days <= MAX_SPAN:
                start, end = ds[0], ds[-1]
        if not end:
            continue
        # 日付を含まない一番長いマスを題名とみなす
        names = [c for c in cells if not find_dates(c, today) and len(c) >= 8
                 and not re.search(r"TEL|電話|〒|@|FAX|ファクス|課|室|係|担当", c[-20:] + c[:12])]
        if not names:
            continue
        title = max(names, key=len)[:150]
        if not CASE_LINK.search(title) or NG_ROW.search(title) or NOT_PUBCOME.search(title):
            continue
        link = page_url
        for href, text in row["links"]:
            if not href.startswith(("mailto:", "javascript:", "#")):
                link = urllib.parse.urljoin(link_base(page, page_url), html.unescape(href))
                break
        out.append((link, title, start, end))
    return out


NG_ROW = re.compile(r"実施しな|実施せず|予告|予定")


# ---------- スマホ用まとめに載せる情報（資料・出し方・問い合わせ先） ----------

HOWTO_HEAD = re.compile(r"^\s*[\d()（）①-⑩.、\s]*(意見の?)?(提出|応募|送付)(の)?(方法|先|手続)|^\s*[\d()（）①-⑩.、\s]*意見の?出し方")
CONTACT_HEAD = re.compile(r"^\s*[\d()（）①-⑩.、\s]*(お?問い?合わ?せ(先)?|担当(課|部署)?|このページに関するお問い合わせ)\s*[:：]?\s*$")
JUNK_LINE = re.compile(r"^送信$|役に立|見つけやす|ページの先頭|ページトップ|このページを印刷|^PDF|Adobe|Acrobat"
                       r"|より良いウェブサイト|おすすめコンテンツ|このページの作成所属|Copyright|個人情報について|^メールでのお問い合わせ")


def take_lines(lines, start, max_lines, max_chars):
    out, total = [], 0
    for line in lines[start: start + max_lines]:
        line = line.strip()
        if not line or JUNK_LINE.search(line):
            continue
        if re.match(r"^(関連情報|関連リンク|目的別|このページを見ている人|よくある質問|SNS|シェア|ツイート|アンケート)", line):
            break   # ページの飾り部分に来たら終わり
        if out and (HOWTO_HEAD.search(line) or CONTACT_HEAD.search(line) or re.match(r"^\d{1,2}[.．\s]", line)):
            break   # 次の見出しに来たら終わり
        out.append(line)
        total += len(line)
        if total >= max_chars:
            break
    return "\n".join(out)


def read_detail(page, page_url):
    """案件ページから、資料のリンク・意見の出し方・問い合わせ先を抜き出す。"""
    files, seen = [], set()
    base = link_base(page, page_url)
    for href, text in page["links"]:
        url = urllib.parse.urljoin(base, html.unescape(href))
        if FILE_EXT.search(urllib.parse.urlparse(url).path) and url not in seen:
            seen.add(url)
            files.append({"name": TITLE_TAIL.sub("", text).strip() or "資料", "url": url})
    lines = page["text"].split("\n")
    howto = contact = ""
    for n, line in enumerate(lines):
        if not howto and HOWTO_HEAD.search(line):
            rest = HOWTO_HEAD.sub("", line).strip(" :：")
            rest = re.sub(r"^[、,・\s]*(及び|は、|、)?[、,・\s]*((提出|応募)?(先|方法|様式)[、,及びび\s]*)*[:：、,\s]*", "", rest)
            howto = ((rest + "\n") if len(rest) > 3 else "") + take_lines(lines, n + 1, 12, 400)
        if CONTACT_HEAD.search(line):
            contact = take_lines(lines, n + 1, 8, 250)   # 最後に出てくる問い合わせ先を使う
    return {"files": files[:20], "howto": howto.strip(), "contact": contact.strip()}


# ---------- 1つの県を調べる ----------

TITLE_TAIL = re.compile(r"\s*[(（](PDF|pdf|Word|Excel)[^)）]*[)）]\s*$")


def clean_title(link_text, page):
    t = TITLE_TAIL.sub("", link_text).strip()
    h1 = TITLE_TAIL.sub("", page.get("h1", "")).strip()
    if len(t) < 8 and len(h1) >= len(t):
        t = h1
    t = re.sub(r"\s*[\[［(（]\s*20\d\d年.*?[\]］)）]\s*", "", t)   # 新潟県のように題名に期間が付いていれば外す
    t = re.sub(r"\s*[(（]\s*\d{1,2}月\d{1,2}日.*?まで\s*[)）]\s*$", "", t)
    t = re.sub(r"\s*[<＜][^>＞]*[>＞]\s*$", "", t).strip() or h1 or link_text
    # かぎかっこの開き・閉じの数をそろえる
    if t.count("「") < t.count("」"):
        t = "「" + t
    elif t.count("「") > t.count("」"):
        t += "」"
    return t


def item_id(url):
    return hashlib.md5(url.encode()).hexdigest()[:10]


def crawl_prefecture(pref, cache, today, log):
    name, start_url = pref["name"], pref["url"]
    results = {}          # url → 記録
    stats = {"hubs": 0, "new_cases": 0, "error": None}

    def get(url):
        time.sleep(WAIT)
        return fetch(url)

    def visit_case(url, link_text, depth, queue):
        prev = cache.get(url)
        today_s = today.isoformat()
        if prev and LIST_PAGE.search(prev.get("title", "")):
            prev = None     # 以前まちがって案件として記録した一覧ページは、開き直して判定し直す
        # 前に「案件の一覧」として奥へ進んだページ（大阪市の「意見を受け付けている案件」など）は、
        # 新しい案件が載る場所なので毎日開き直す
        recheck = None    # 締切がわかっている案件を、募集期間の変更（延長など）がないか見直すときの前回の記録
        if prev and not prev.get("list"):
            # 締切が過ぎたもの・最近見たものは開き直さない
            if prev.get("deadline") and prev["deadline"] < today_s:
                results[url] = prev
                return
            if prev.get("deadline") and "detail" in prev:
                # 募集期間が延びることがあるので、週に1回と、締切の前日・当日には開き直す
                near = prev["deadline"] <= (today + timedelta(days=1)).isoformat()
                stale = prev.get("checked", "") <= (today - timedelta(days=RECHECK_OPEN_DAYS)).isoformat()
                if prev.get("checked") == today_s or not (near or stale):
                    results[url] = prev
                    return
                recheck = prev
            elif not prev.get("deadline") and prev.get("checked", "") > (today - timedelta(days=RECHECK_DAYS)).isoformat():
                results[url] = prev
                return
        if stats["new_cases"] >= MAX_CASES:
            if recheck:
                results[url] = recheck
            return
        stats["new_cases"] += 1
        try:
            final, page_html = get(url)
        except Exception as e:
            log(f"    開けませんでした: {url}（{e}）")
            if recheck:
                results[url] = recheck     # 見直しで開けなかっただけなので、前回の記録を残す
            return
        page = read_page(page_html)
        body = page["text"]
        start, end, pos = find_period(body, today)
        # 募集期間が2つ以上書かれているページは、個別の案件ではなく一覧ページとみなして奥へ進む
        def count_periods(t):
            return sum(1 for m in PERIOD_WORDS.finditer(t) if find_dates(t[m.end(): m.end() + 160], today))
        # 題名や見出しに募集期間が入っている案件ページ（墨田区など）は、同じ期間が本文と合わせて何度も
        # 数えられて一覧と見誤るので、題名・見出しの分は差し引く
        period_hits = max(0, count_periods(body)
                          - count_periods(unicodedata.normalize("NFKC", page.get("title", "")))
                          - count_periods(unicodedata.normalize("NFKC", page.get("h1", ""))))
        is_list = bool(LIST_PAGE.search(page.get("h1", "")) or LIST_PAGE.search(link_text))
        queued = False
        if (period_hits >= 3 or is_list or not end) and depth < MAX_DEPTH:
            hubs, cases = classify_links(page, final, today)
            hub_like = PUBCOME.search(link_text + page.get("h1", ""))
            if cases and (period_hits >= 3 or is_list or (len(cases) >= 3 and hub_like)):
                queue.append((final, depth + 1, page))
                queued = True
        if period_hits >= 3 or is_list or (end and not looks_like_pubcome(link_text, page, pos)):
            start = end = None      # 一覧ページや、意見募集ではないページ（職員募集など）は案件として数えない
        if DEBUG:
            log(f"    案件? {end} {'' if end else '×'} {link_text[:50]} ({period_hits}) {url}")
        if recheck and not end:
            # 見直しで締切が読み取れなかったときは、案件を消さずに前回の記録を残す
            results[url] = recheck
            return
        if recheck and DEBUG and end.isoformat() != recheck["deadline"]:
            log(f"    締切が変わりました: {recheck['deadline']} → {end.isoformat()} {url}")
        results[url] = {
            "id": item_id(url),
            "pref": name,
            "title": clean_title(link_text, page),
            "url": url,
            "start": start.isoformat() if start else None,
            "deadline": end.isoformat() if end else None,
            "checked": today_s,
            "first_seen": (prev or {}).get("first_seen", today_s),
        }
        if queued:
            results[url]["list"] = True
        if end:
            results[url]["detail"] = read_detail(page, final)

    try:
        final, page_html = get(start_url)
    except Exception as e:
        stats["error"] = str(e)[:120]
        log(f"  {name}: 一覧ページが開けませんでした（{e}）")
        return results, stats

    def add_rows(page, url):
        for link, title, start, end in row_items(page, url, today):
            key = link + "#" + item_id(title)
            prev = cache.get(key) or {}
            results[key] = {
                "id": item_id(key), "pref": name, "title": title, "url": link,
                "start": start.isoformat() if start else None, "deadline": end.isoformat(),
                "checked": today.isoformat(), "first_seen": prev.get("first_seen", today.isoformat()),
            }

    queue = [(final, 0, read_page(page_html))]
    visited = {final}
    while queue:
        url, depth, page = queue.pop(0)
        add_rows(page, url)
        hubs, cases = classify_links(page, url, today)
        for c_url, c_text in cases:
            if c_url not in visited:
                visited.add(c_url)
                visit_case(c_url, c_text, depth, queue)
        if depth >= MAX_DEPTH:
            continue
        for h_url, h_text in hubs:
            if h_url in visited or stats["hubs"] >= MAX_HUBS:
                continue
            visited.add(h_url)
            stats["hubs"] += 1
            try:
                h_final, h_html = get(h_url)
            except Exception as e:
                log(f"    開けませんでした: {h_url}（{e}）")
                continue
            h_page = read_page(h_html)
            if DEBUG:
                log(f"  一覧 {h_text[:50]} {h_url}")
            # 一覧ページのように見えて実は1件の案件ページだった、という場合にも対応する
            start, end, _ = find_period(h_page["text"], today)
            h_hubs, h_cases = classify_links(h_page, h_final, today)
            if end and len(h_cases) < 3 and not LIST_PAGE.search(h_page.get("h1", "")):
                visit_case(h_url, h_text, MAX_DEPTH, queue)
            else:
                queue.append((h_final, depth + 1, h_page))
    return results, stats


# ---------- タグ付け・保存 ----------

def tag_item(item, tag_defs):
    return [t["name"] for t in tag_defs if any(k in item["title"] for k in t["keywords"])]


# ---------- 同じ案件を1つにまとめる ----------

# 題名から外す決まり文句。報道発表の日付・「募集開始のお知らせ」・「意見募集の実施について」など
CASE_WORDS = re.compile(
    r"(令和\s*(\d+|元)|平成\s*\d+|20\d\d)\s*年度?|\d{1,2}月\d{1,2}日"
    r"|パブリック・?コメント|パブコメ|意見公募|意見提出手続(き)?|意見・情報|(御|ご)?意見|募集中|受付中|募集|公募|開始|お知らせ"
    r"|実施|について|に関する|に対する|に係る|への|ページはこちら|案件|期間|一覧表|一覧|その他|現在"
    r"|(県|都|道|府|市|区|町|村)?民の皆さん|皆さん|します|しています|素案|原案|中間案|案|[のをはが]"
    r"|[「」『』()（）\[\]［］【】<>＜＞〈〉・、。,:：!！\s]")
NOTICE = re.compile(r"^\s*\d{1,2}月\d{1,2}日|お知らせ")   # 報道発表・お知らせのページの題名


def case_core(title):
    """題名から決まり文句を外した「中身の名前」。一覧ページの題名（「令和8年度 パブリックコメント」など）は空になる。"""
    return CASE_WORDS.sub("", unicodedata.normalize("NFKC", title))


def merge_same_cases(items):
    """同じ県・市区で募集期間が同じ案件のうち、中身の名前が同じもの（片方がもう片方の後ろの部分と同じものも含む）を1つにまとめる。
    同じ案件が案件ページと報道発表・お知らせ・広報のページの両方から見つかったときや、
    案件の一覧ページそのものを1件と読んでしまったとき（中身の名前が空になる）に、2件と数えないようにする。
    「〜条例」と「〜条例施行規則」のように後ろが違うものは別の案件として残す。
    残すのは、中身の名前がくわしいもの → 資料や出し方を読み取れたもの → 報道発表・お知らせでないもの → 先に見つけたもの。
    戻り値: (残した案件, {外した案件番号: 残した案件番号})"""
    def rank(it):
        det = it.get("detail") or {}
        return (-len(case_core(it["title"])), not det.get("howto"), -len(det.get("files", [])),
                bool(NOTICE.search(it["title"])), it["first_seen"], it["id"])
    items = list(items)
    kept, merged = [], {}
    for it in sorted(items, key=rank):
        core = case_core(it["title"])
        same = next((k for k in kept if k["pref"] == it["pref"] and k["deadline"] == it["deadline"]
                     and (not k.get("start") or not it.get("start") or k["start"] == it["start"])
                     and case_core(k["title"]).endswith(core)), None)
        if same:
            merged[it["id"]] = same["id"]
        else:
            kept.append(it)
    return [it for it in items if it["id"] not in merged], merged   # 並びは元のまま


def main(list_file=PREF_FILE, data_file=DATA_FILE):
    """list_file の一覧（都道府県や市区町村）を見回って data_file に保存する。
    市区町村版（../市区町村レベル/fetch.py）もこの関数を使う。記録の "pref" には県名・市区町村名が入る。"""
    global DATA_FILE
    DATA_FILE = data_file
    only = set(sys.argv[1:])
    listed = json.loads(list_file.read_text(encoding="utf-8"))
    prefs = [p for p in listed.get("prefectures") or listed.get("areas")
             if not only or p["name"] in only]
    tag_defs = json.loads(KEYWORDS_FILE.read_text(encoding="utf-8"))["tags"]
    old = json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else {}
    cache = old.get("pages", {})
    today = now_jst().date()
    logs = []

    def run(pref):
        lines = []
        res, stats = crawl_prefecture(pref, cache, today, lines.append)
        return pref, res, stats, lines

    pages = {u: r for u, r in cache.items() if r["pref"] not in {p["name"] for p in prefs}}
    status = old.get("status", {})
    with ThreadPoolExecutor(max_workers=10) as ex:
        for pref, res, stats, lines in ex.map(run, prefs):
            # 前に見つけた募集中の案件は、今回たどり着けなくても締切までは残す
            # （奥深くにある案件は、サイトの一時的な不調などで見回りから漏れることがあるため）
            for u, r in cache.items():
                if (r["pref"] == pref["name"] and u not in res and (r.get("deadline") or "") >= today.isoformat()
                        and not LIST_PAGE.search(r.get("title", ""))):
                    res[u] = r
            pages.update(res)
            n_open = sum(1 for r in res.values() if r.get("deadline") and r["deadline"] >= today.isoformat())
            status[pref["name"]] = {"url": pref["url"], "error": stats["error"], "open": n_open,
                                    "checked": today.isoformat()}
            print(f"{pref['name']}: 募集中 {n_open} 件（新しく開いたページ {stats['new_cases']}、一覧 {stats['hubs']}）"
                  + (f" ※{stats['error']}" if stats["error"] else ""))
            for line in lines:
                print(line, file=sys.stderr)

    # 締切から時間がたった記録と、締切が読み取れないまま古くなった記録は捨てる
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    pages = {u: r for u, r in pages.items()
             if (r.get("deadline") or r.get("checked", "")) >= cutoff}

    items = []
    for r in pages.values():
        if r.get("deadline") and r["deadline"] >= today.isoformat():
            it = dict(r)
            it["tags"] = tag_item(it, tag_defs)
            if it.get("start") and it["start"] > today.isoformat():
                continue    # まだ募集が始まっていないもの（読み間違いも多いので載せない）
            items.append(it)
    # 同じ案件が2回見つかったときは1つにまとめる
    def short_title(it):
        # 先頭の「【募集期間:令和8年12月11日から…】」は外す（墨田区。残すと締切が同じ別の案件が1つにまとめられてしまう）
        t = re.sub(r"^【[^】]*(期間|\d+月\d+日)[^】]*】", "", it["title"])
        return re.sub(r"[「」『』()（）\s]|案|素案|について.*$|への.*$|に(対|関)する.*$", "", t)[:12]
    # 同じページが一覧表と案件ページの両方から見つかったとき。締切が食い違うことがある
    # （埼玉県は一覧表に10/30、案件ページに10/31と書いていた）ので、間に合わなくならないよう早いほうを使う
    # （どちらを残すかの順番を変えると案件番号が変わり、投稿済みのリンクや要約が使えなくなるので変えない）
    prev_ids = {it["id"] for it in old.get("items", [])}
    same_page = {}
    for it in sorted(items, key=lambda it: len(it["url"])):
        k = (it["url"], short_title(it))
        if k not in same_page:
            same_page[k] = it
            continue
        kept = same_page[k]
        if it["id"] in prev_ids and kept["id"] not in prev_ids:
            # 前回載っていた案件が、あとから一覧表でも読めるようになったときは、前回の案件番号を残す（山形県）
            # （並び順は変えずに中身だけ入れ替える。並び順を変えると、この後のまとめ方まで変わってしまう）
            kept, it = it, kept
            same_page[k] = kept
        kept["deadline"] = min(kept["deadline"], it["deadline"])
        if "detail" not in kept and "detail" in it:
            kept["detail"] = it["detail"]   # 資料・出し方・問い合わせ先は、読み取ってあるほうのものを使う
    # 別の住所で見つかったとき
    uniq = {}
    for it in same_page.values():
        uniq.setdefault((it["pref"], it["deadline"], short_title(it)), it)
    # 題名の言い回しが違う別のページ（報道発表・お知らせ・案件の一覧ページなど）からも見つかったとき
    items, merged = merge_same_cases(uniq.values())
    items.sort(key=lambda it: (it["deadline"], it["pref"]))

    DATA_FILE.write_text(json.dumps({
        "updated": now_jst().isoformat(timespec="minutes"),
        "status": status,
        "items": items,
        "merged": merged,
        "pages": pages,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n合計 募集中 {len(items)} 件（{len({it['pref'] for it in items})} か所）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
