"""分组资格不能缩小入选组的统计范围。"""

import pytest

from core.chain.group_scope import group_plan


def test_subset_is_a_group_qualifier_not_a_detail_filter():
    p = group_plan("只看出现过拒收的站点，列出全部运单笔数和拒收笔数。")
    assert p.qualify_all and not p.multiple
    assert "HAVING" in "".join(p.guidance())


def test_independent_conditions_can_overlap():
    p = group_plan("筛选至少一笔加急也至少有一笔迟到的路线，统计全部配送总额")
    assert p.qualify_all and p.multiple
    assert "AND" in "".join(p.guidance())


def test_constant_value_is_not_a_grouping_key():
    p = group_plan("哪些队员全部使用同一种器材？返回唯一器材和训练次数。")
    assert p.constant and "COUNT(DISTINCT" in "".join(p.guidance())


@pytest.mark.parametrize(
    "text",
    [
        "只列拒收的运单明细。",
        "出现过延误的站点有哪些？",
        "每个站点的全部运单笔数和拒收笔数。",
        "无需全部使用同一种器材，列出唯一器材和训练次数。",
        "只看出现过拒收的站点，统计拒收笔数。",
        "只看出现过拒收的站点，列出全部运单笔数或者迟到笔数。",
        "为已有 SQL 统计全部运单笔数。",
    ],
)
def test_no_guessing_when_qualification_or_total_is_missing(text):
    assert not group_plan(text).guidance()


def test_simultaneous_qualification_and_explicit_deletion_filter():
    q = "哪些队伍既开过没有到期时间的运单，又开过评级为2的运单？忽略已删除记录，返回全部记录数。"
    p = group_plan(q)
    assert p.direct and p.multiple and p.active_only
    assert not group_plan(q.replace("忽略", "不要忽略")).active_only


def test_constant_paraphrase_still_checks_the_whole_group():
    q = "找出始终只用一个器材的队伍，列出器材和训练笔数。"
    p = group_plan(q)
    assert p.direct and p.constant and "COUNT(DISTINCT" in "".join(p.guidance())
    assert not group_plan(q.replace("始终", "不需要始终")).guidance()
