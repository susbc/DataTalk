"""只驻留在当前检索快照中的图谱词法索引。字段名和说明不进入向量文档。"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from core.chain.semantic_ir import _FIELDS
from core.chain.stored_counts import _NOUNS
from core.knowledge.visibility import owned
from core.live_db.schema_recall import _ALIASES


_HAN = r"\u3400-\u4dbf\u4e00-\u9fff"
_WORDS = re.compile(rf"[{_HAN}]+|[^\W{_HAN}]+")
_CHINESE = re.compile(rf"[{_HAN}]")
_REQUEST = re.compile(r"查询|搜索|查找|查看|显示|帮我|请问|统计|多少|哪些")
_FILLERS = {"a", "an", "and", "by", "for", "from", "in", "of", "select", "show", "the", "to", "with"}
_QUALIFIED = re.compile(r"(?![\d.-]+$)[\w$-]+(?:\.[\w$-]+)+")


def _vocabulary():
    """复用已有业务词典。只将这些受控词映射到标识符，英文输入仍需精确匹配。"""
    words = defaultdict(set)
    for title, names in _ALIASES.items():
        words[title].update(names.split())
    words["买家"].update(("buyer", "buyers"))
    for name, title in _NOUNS.items():
        words[title].update((name, name + "s"))
    for title, name in _FIELDS.items():
        words[title].add(name)
    reverse = defaultdict(set)
    for title, names in words.items():
        for word in names:
            reverse[word].add(title)
    return tuple(sorted(words)), reverse


_TITLES, _WORDS_TO_TITLES = _vocabulary()
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _concepts(text, identifier):
    if _CHINESE.search(text):
        normalized = text.casefold()
        for title in _TITLES:
            if title.casefold() in normalized:
                yield title, 0.85
    if identifier:
        tokens = re.findall(r"[a-z0-9]+", _CAMEL.sub("_", text).casefold())
        for title in _WORDS_TO_TITLES.get("_".join(tokens), ()):
            yield title, 1.0
        for i, token in enumerate(tokens):
            # 复合标识符的中心词通常靠后。长名称中的单个词仅作为辅助证据。
            for title in _WORDS_TO_TITLES.get(token, ()):
                yield title, (0.94 if i == len(tokens) - 1 else 0.88) / (1 + 0.1 * max(0, len(tokens) - 2))


def is_qualified(query: str) -> bool:
    return bool(_QUALIFIED.fullmatch(query.strip()))


def _terms(text: str) -> set[str]:
    """保留完整的英文标识符，中文按连续双字检索，避免只因共享单字产生匹配。"""
    result = set()
    for word in _WORDS.findall(text):
        if _CHINESE.match(word):
            result.update(word[i:i + 2] for i in range(len(word) - 1))
            if len(text) == 1:
                result.add(word)
        elif word.strip("_"):
            result.add(word)
    return result


def _description(item) -> str:
    for key in ("description", "comment"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def active_tables(tables):
    """图谱正常读取已过滤停用项。兼容旧数据和外部适配器中的非文本属性。"""
    for table in tables:
        if (not isinstance(table, dict) or not isinstance(table.get("name"), str)
                or not table["name"].strip() or type(table.get("database_id")) not in (str, int, type(None))
                or not owned(table, table.get("database_id"))):
            continue
        text = table.get("description")
        yield table if text is None or isinstance(text, str) else dict(table, description=None)


@dataclass(frozen=True, slots=True)
class SchemaTable:
    database_id: str | int | None
    name: str
    description: str
    columns: tuple[tuple[str, str], ...]

    @classmethod
    def from_graph(cls, table):
        database_id, name = table.get("database_id"), table["name"]
        columns = []
        fields = table.get("columns")
        for field in fields if isinstance(fields, (tuple, list)) else ():
            if (not isinstance(field, dict) or not isinstance(field.get("name"), str)
                    or not field["name"].strip() or field.get("table_name") not in (None, name)
                    or not owned(field, database_id)):
                continue
            columns.append((field["name"], _description(field)))
        return cls(database_id, name, _description(table), tuple(sorted(columns)))


@dataclass(frozen=True, slots=True)
class _Entry:
    row: int
    column: str | None
    reason: str
    text: str
    term_count: int
    matched_alias: str | None = None

    def score(self, query: str, terms: set[str], count: int) -> float:
        value = self.text.casefold().strip()
        if self.reason.endswith("_name"):
            # id 不应因为下划线拆词而命中每个 customer_id / product_id。
            if value == query or value in terms or (_CHINESE.search(value) and value in query):
                return 1.0 if self.column is None else 0.95
            return 0.0
        # 说明短语的直接命中优先于若干零散词重合。
        if value == query or (count == self.term_count and value in query):
            return 0.9 if self.column is None else 0.89
        # 长短语仅重合一个双字词时容易错配，例如“发票编号”和“航班编号”。
        if count == 1 and min(len(terms), self.term_count) > 1 and all(_CHINESE.match(t) for t in terms):
            return 0.0
        coverage = count / min(len(terms), self.term_count)
        return 0.5 + 0.25 * coverage + 0.1 * min(count / 5, 1.0)


class SchemaIndex:
    """按库保存词到属性的倒排表。索引行号与表文档行号一一对应。"""

    def __init__(self, tables: tuple[SchemaTable, ...]):
        self.tables = tables
        self._postings = {}
        self._entries = []
        self._qualified = {}
        self._concepts = defaultdict(lambda: defaultdict(dict))
        self._sizes = Counter(t.database_id for t in tables if type(t.database_id) in (str, int))
        for row, table in enumerate(tables):
            if type(table.database_id) not in (int, str):
                continue
            postings = self._postings.setdefault(table.database_id, defaultdict(list))
            self._add(postings, row, None, "table_name", table.name)
            self._add(postings, row, None, "table_description", table.description)
            for name, description in table.columns:
                entry = self._add(postings, row, name, "column_name", name)
                # 同库内折叠大小写后有歧义时不猜测归属。
                key = (table.database_id, f"{table.name}.{name}".casefold())
                self._qualified[key] = entry if key not in self._qualified else None
                self._add(postings, row, name, "column_description", description)
        # 没有专门的买家表时，用户或客户是可能的检索入口。汇总列 buyer_count 不代表买家表。
        for concepts in self._concepts.values():
            if any(entry.column is None for _, entry in concepts.get("买家", {}).values()):
                continue
            for title in ("用户", "客户"):
                for row, evidence in concepts.get(title, {}).items():
                    if row not in concepts["买家"] or evidence[0] > concepts["买家"][row][0]:
                        concepts["买家"][row] = evidence
        # 只为同库多表共有的词记录文档频率。同一张表内重复多次仍算一个文档。
        self._shared = {
            db: {term: n for term, entries in postings.items()
                 if len(entries) > 1 and (n := len({self._entries[i].row for i in entries})) > 1}
            for db, postings in self._postings.items()
        }

    def _add(self, postings, row, column, reason, text):
        terms = _terms(text.casefold().strip())
        entry = _Entry(row, column, reason, text, len(terms))
        if terms:
            idx = len(self._entries)
            self._entries.append(entry)
            for term in terms:
                postings[term].append(idx)
            concepts = self._concepts[self.tables[row].database_id]
            for title, weight in _concepts(text, reason.endswith("_name")):
                # 一个概念在同表出现多次只计最强的一次，不因列多而提高排名。
                candidates = concepts[title]
                strength = weight if column is None else weight * 0.75
                if row not in candidates or candidates[row][0] < strength:
                    candidates[row] = (strength, entry)
        return entry

    def _expand(self, query, database_id, best):
        """中文词检索英文目录。库内越常见的概念、越靠后的证据，权重越低。"""
        aliases = self._concepts.get(database_id, {})
        size = self._sizes[database_id]
        matched = defaultdict(list)
        query = re.sub(r"\s+", "", query)
        owners = set()
        for title, candidates in aliases.items():
            if title.casefold() not in query:
                continue
            rarity = 1 - 0.35 * len(candidates) / size
            peak = max(s for s, _ in candidates.values())
            for row, (strength, entry) in candidates.items():
                matched[row].append((strength * rarity, title, entry))
                if entry.column is None and strength == peak:
                    owners.add(row)
        for row, reasons in matched.items():
            reasons.sort(key=lambda r: (-r[0], r[1]))
            strongest, title, entry = reasons[0]
            extra = sum(item[0] for item in reasons[1:4])
            # 每个实体的最强表级命中各自保留，避免宽表的大量重复字段挤掉联查对象。
            score = min(0.88, 0.48 + 0.28 * strongest + 0.04 * extra + 0.065 * (row in owners))
            previous = best.get(row)
            if previous is not None and previous[0] >= 0.95:
                continue
            if previous is None or score > previous[0]:
                best[row] = (score, replace(entry, matched_alias=title))
            elif extra:
                best[row] = (min(0.94, previous[0] + 0.012 * extra), previous[1])

    def matches(self, query: str, database_id: str | int) -> dict[int, tuple[float, _Entry]]:
        if type(database_id) not in (str, int) or not query or not query.strip():
            return {}
        postings = self._postings.get(database_id)
        if not postings:
            return {}
        query = query.casefold().strip()
        if is_qualified(query):
            entry = self._qualified.get((database_id, query))
            return {entry.row: (1.0, entry)} if entry is not None else {}
        terms = (_terms(_REQUEST.sub(" ", query).strip()) - _FILLERS) or _terms(query)
        counts = Counter()
        for term in terms:
            counts.update(postings.get(term, ()))
        best = {}
        shared = self._shared[database_id]
        support = defaultdict(set)
        strongest = Counter()
        for idx in sorted(counts):
            entry = self._entries[idx]
            score = entry.score(query, terms, counts[idx])
            if not score:
                continue
            if (entry.column is not None and len(terms) > 1 and len(entry.text) <= 2
                    and entry.text.isascii() and entry.text.casefold() in shared):
                # 自然语言夹带的 ID、分区等短列名通常为多张表共有，不能盖过业务主体。
                score = 0.45
            elif entry.reason == "column_description" and counts[idx] < len(terms):
                # 长问句中的局部短语不能按整句精确命中计分。短说明、跨表重复说明
                # 只作辅助证据，尤其不能用“金额”“状态”等共有列压过多个独立实体。
                matched = terms.intersection(_terms(entry.text.casefold().strip()))
                if len(matched) == 1 and entry.term_count > 1 and len(next(iter(matched))) <= 2:
                    continue
                freq = min(shared.get(t, 1) for t in matched)
                specificity = 0.52 + 0.48 / freq
                score = 0.46 + (score - 0.45) * specificity * (0.53 + min(0.4, len(matched) * 0.065))
                support[entry.row].update(matched)
                strongest[entry.row] = max(strongest[entry.row], len(matched))
            if entry.row not in best or score > best[entry.row][0]:
                best[entry.row] = (score, entry)
        for row, evidence in support.items():
            score, entry = best[row]
            if entry.reason == "column_description" and score < 0.89:
                best[row] = min(0.88, score + 0.015 * min(4, len(evidence) - strongest[row])), entry
        if _CHINESE.search(query):
            self._expand(query, database_id, best)
        return best

    def search(self, query: str, database_id: str | int, top_k: int) -> list[dict]:
        if top_k <= 0:
            return []
        hits = self.matches(query, database_id)
        ranked = sorted(hits, key=lambda row: (-hits[row][0], self.tables[row].name))
        return [
            {
                "database_id": database_id, "table_name": self.tables[row].name,
                "column_name": hits[row][1].column, "reason": hits[row][1].reason,
                "matched_text": hits[row][1].text, "score": hits[row][0],
                **({"matched_alias": hits[row][1].matched_alias} if hits[row][1].matched_alias else {}),
            }
            for row in ranked[:top_k]
        ]
