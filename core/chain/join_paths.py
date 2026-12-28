"""从当前可见目录找候选业务键。未验证的路径只用于提示，不能授权或生成 ON 条件。"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from ..database_id import same_database_id
from ..knowledge.visibility import owned


_SCOPES = {"tenant": "租户", "workspace": "工作区"}


@dataclass(frozen=True)
class KeyPair:
    left: str
    source: str
    right: str
    target: str
    condition: str = ""
    type_field: str = ""

    def describe(self) -> str:
        return f"{self.left}.{self.source} ↔ {self.right}.{self.target}{self.condition}"


def _compatible(a, b):
    def base_type(col):
        return str(col.get("column_type") or "").upper().partition("(")[0].strip()

    db = a.get("database_id")
    return (same_database_id(db, b.get("database_id")) and owned(a, db) and owned(b, db)
            and bool(base_type(a)) and base_type(a) == base_type(b))


def _weight(table, column):
    field = column["column_name"].lower()
    stem = field.rsplit("_", 1)[0]
    tokens = table.lower().rsplit(".", 1)[-1].split("_")
    entity = stem in tokens or f"{stem}s" in tokens
    # 租户等范围键可能也是复合主键的一部分。除非关联的是该实体本身，
    # 否则不能单凭它把同一范围内的两组业务记录做笛卡尔积。
    if stem in _SCOPES:
        if tokens[-1] not in {stem, f"{stem}s"} and tokens != [stem, "info"]:
            return 0
    if column.get("is_primary_key") or "唯一" in str(column.get("column_comment") or ""):
        return 3
    if entity:
        return 2
    return 0 if field.endswith("_code") else 1


def shared_scopes(pair, columns):
    """共享范围键供核对业务键的作用域，不据此推断新的等值条件。"""
    a, b = columns[pair.left], columns[pair.right]
    for name in sorted(a.keys() & b.keys()):
        stem = name.lower().rsplit("_", 1)[0]
        if (
            stem in _SCOPES and name.lower().endswith(("_id", "_key", "_no", "_code"))
            and name not in {pair.source, pair.target} and _compatible(a[name], b[name])
        ):
            yield name, _SCOPES[stem]


def _common(left, right, keys):
    """每对表只举一个最有把握的键，避免把所有同名属性都拼成联合条件。"""
    a, b = keys[left], keys[right]
    choices = []
    for name in a.keys() & b.keys():
        if _compatible(a[name], b[name]):
            strength = max(_weight(left, a[name]), _weight(right, b[name]))
            if strength:
                choices.append((strength, name))
    if not choices:
        return None
    choices.sort(reverse=True)
    if len(choices) > 1 and choices[0][0] == choices[1][0]:
        return None
    strength, name = choices[0]
    return strength, KeyPair(left, name, right, name)


def _conditional(left, right, keys, columns, query):
    """多态 ID 仅在同前缀类型枚举、两端字段注释和问句共同指向某一实体时提示。"""
    for name, col in keys[left].items():
        if not name.lower().endswith("_id"):
            continue
        kind = name[:-3] + "_type"
        discriminator = columns[left].get(kind, {})
        if not owned(discriminator, col.get("database_id")):
            continue
        enum = str(discriminator.get("column_comment") or "")
        for value, entity in re.findall(r"(\d+)\s*[-=]\s*([一-鿿]+)", enum):
            if (
                entity not in query
                or entity + "id" not in str(col.get("column_comment") or "").lower()
            ):
                continue
            targets = [
                target
                for target, other in keys[right].items()
                if target.lower().endswith("_id")
                and _compatible(col, other)
                and entity in str(other.get("column_comment") or "")
            ]
            if len(targets) == 1:
                yield KeyPair(left, name, right, targets[0], f"（限 {left}.{kind}={value}）", kind)


def _two_bridges(left, right, keys, relevance):
    """按中间键倒排，只检查两侧都有实体键证据的路径。热门字段不做全库笛卡尔积。"""
    incoming = defaultdict(list)
    outgoing = defaultdict(list)
    for mid, fields in keys.items():
        if mid in (left, right) or len(fields) < 2 or is_summary(mid):
            continue
        for start, end, index in ((left, mid, incoming), (mid, right, outgoing)):
            edge = _common(start, end, keys)
            if edge and edge[0] >= 2:
                for name in fields.keys() - {edge[1].source}:
                    index[name].append(edge)

    best, path = None, []
    for name in incoming.keys() & outgoing.keys():
        if len(incoming[name]) * len(outgoing[name]) > 64:
            continue
        for first_weight, first in incoming[name]:
            for last_weight, last in outgoing[name]:
                a, b = first.right, last.left
                if a == b or first.source == last.source:
                    continue
                middle = _common(a, b, keys)
                if not middle or middle[0] < 2 or middle[1].source != name:
                    continue
                score = (
                    relevance.get(a, 0) + relevance.get(b, 0),
                    first_weight + middle[0] + last_weight,
                )
                if best is None or score > best:
                    best, path = score, [first, middle[1], last]
                elif score == best:
                    path = []
    # 无三跳路径时可以继续评估弱直连，存在并列解时则不应误退到弱直连。
    return path if best is not None else None


def _candidate_pair(left, right, columns, keys, query, relevance):
    """先核对直接关系和单桥表，缺少可靠路径时再试两张中间表。"""
    if not keys.get(left) or not keys.get(right):
        return []
    strength, direct = _common(left, right, keys) or (0, None)
    if direct:
        # 同一个维度在事实表里可能扮演两个角色，按角色分别关联。
        roles = []
        for a, b in ((left, right), (right, left)):
            for field, col in keys[a].items():
                if (
                    field.endswith("_" + direct.source)
                    and _compatible(col, keys[b][direct.source])
                    and (field.casefold() in query or re.search(r"双方|两边|对方|对手方|分别|转账", query))
                ):
                    roles.append(KeyPair(a, field, b, direct.source, "（另一角色，另取别名）"))
        named_roles = [pair for pair in roles if pair.source.casefold() in query]
        if named_roles or len(roles) == 1:
            return [direct, *(named_roles or roles)]
        if strength >= 2:
            return [direct]
    pairs = [
        pair
        for a, b in ((left, right), (right, left))
        for pair in _conditional(a, b, keys, columns, query)
    ]
    if pairs:
        return pairs if len(pairs) == 1 else []

    # 两个角色列都带前缀时不存在同名直连，必须同时有明确的角色需求和唯一维度键。
    roles = []
    for a, b in ((left, right), (right, left)):
        for name, column in keys[b].items():
            if _weight(b, column) < 2:
                continue
            fields = [f for f, c in keys[a].items()
                      if f.endswith("_" + name) and _compatible(c, column)]
            if len(fields) == 2 and (
                re.search(r"双方|两边|转账|起终点|起点.*终点", query)
                or all(field.casefold() in query for field in fields)
            ):
                roles.extend(KeyPair(a, field, b, name, "（分角色取别名）") for field in fields)
    if roles:
        return roles if len(roles) == 2 else []

    # 先比较路径中较弱的一跳。只有两跳都比直连更可信，才绕过同名直连。
    # 同等证据时按中间表独有的业务命中消歧，不能用目录顺序替用户做决定。
    best, path = None, []
    for mid in keys:
        if mid in (left, right) or len(keys.get(mid, ())) < 2 or is_summary(mid):
            continue
        first_weight, first = _common(left, mid, keys) or (0, None)
        if first_weight <= strength:
            continue
        second_weight, second = _common(mid, right, keys) or (0, None)
        if second_weight <= strength or first.target == second.source:
            continue
        score = (
            min(first_weight, second_weight),
            relevance.get(mid, 0),
            max(first_weight, second_weight),
        )
        if best is None or score > best:
            best, path = score, [first, second]
        elif score == best:
            path = []
    if best is not None:
        return path
    longer = _two_bridges(left, right, keys, relevance)
    if longer is not None:
        return longer
    return [direct] if direct else []


def candidate_path(left, right, columns, ranked, query, *, relevance=None, entities=()):
    """把明确要求的其他实体接到已有路径，最多四张物理表。不靠表顺序打破同分。"""
    keys = {}
    counts = Counter(t.casefold() for t in columns)
    for name, fields in columns.items():
        if counts[name.casefold()] > 1 or not fields:
            continue
        # 即使每条边单独同库，也不能经由同名中间表的两列跨库拼接。
        db = next(iter(fields.values())).get("database_id")
        if any(not same_database_id(db, c.get("database_id")) for c in fields.values()):
            continue
        names = Counter(k.casefold() for k in fields)
        keys[name] = {
            k: v for k, v in fields.items()
            if k.lower().endswith(("_id", "_key", "_no", "_code"))
            and names[k.casefold()] == 1 and v.get("table_name") in (None, name)
            and v.get("column_name") == k and owned(v, db)
        }
    if relevance is None:
        relevance = dict.fromkeys(ranked, 1)
    requested = {left, right, *entities}
    path = []
    if entities:
        # 先在需求涉及的实体中找路，避免不必要的宽表捷径挤掉明确要求的第四张表。
        local = {name: keys[name] for name in requested if name in keys}
        path = _candidate_pair(left, right, columns, local, query, relevance)
        if not path:
            detail = {name: fields for name, fields in keys.items()
                      if name in requested or relevance.get(name, 0) >= 0}
            path = _candidate_pair(left, right, columns, detail, query, relevance)
    if not path:
        path = _candidate_pair(left, right, columns, keys, query, relevance)
    if not path or not entities:
        return path

    connected = {name for pair in path for name in (pair.left, pair.right)}
    for target in entities:
        if target in connected or len(connected) >= 4:
            continue
        best, extension = None, []
        for start in sorted(connected):
            branch = _candidate_pair(start, target, columns, keys, query, relevance)
            if not branch:
                continue
            names = {name for pair in branch for name in (pair.left, pair.right)}
            if len(names | connected) > 4 or names & connected != {start}:
                continue
            strength = min(
                max(_weight(p.left, keys[p.left][p.source]), _weight(p.right, keys[p.right][p.target]))
                for p in branch
            )
            score = (-len(names), strength)
            if best is None or score > best:
                best, extension = score, branch
            elif score == best:
                extension = []
        path.extend(extension)
        connected.update(name for pair in extension for name in (pair.left, pair.right))
    return path


def is_summary(table):
    return str(table).lower().startswith(("dws_", "dwm_", "ads_"))
