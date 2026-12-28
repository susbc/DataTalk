"""固定改写题、前期留出题与新留出题。各组独立统计，不改变原验收集。"""
import json
from pathlib import Path

from eval.business_v1 import digest, load_cases

HERE = Path(__file__).resolve().parent
LOCK = {
    "novel": ("novel.json", "ae8773ae01239f0c9802cd40cc6153e519b25328b730c196a10ce54bb1792402"),
    "blind": ("blind/cases.json", "f58b1fa1222805dbc98b76429bfb1911e9fd9cc12ef23c24965359186a29e788"),
    "variants": ("paraphrases.json", "fb6b02539810ff304723fd5fb16a917bf404eab72a7a92e666b885fed240fdec"),
    "holdout": ("holdout/cases.json", "4f25d0267cfa26133fe067048ebe0aba865be28a452dc54cb1eefbef0ba6cd71"),
    "unseen": ("unseen/cases.json", "49f344d30a1faddb6aa354af0b8262091206db79734c11ce504f078caa3c2b1d"),
    "reworded": ("reworded.json", "df6a24909f06485a43f468d7db90e531b6622bc4c11750e3b14a1f59b7bea1f4"),
    "fresh": ("fresh/cases.json", "4dcaecae311e8fb1d836977db49899c2f6d60d8ad74ad48b18f95c06446ba604"),
    "nextset": ("nextset/cases.json", "cf351a68c1eef09379811130e1c94cd0b22a3d6c6511e18cbef169458c4c9bfe"),
    "nextwords": ("nextwords.json", "1556458d9fb1ab5bae7ffde077928da52711656684251d82e610e015abf8dbf9"),
    "vista": ("vista/cases.json", "fc8ed11f2e0303e281b8fdc4ad59b59f75ef4ee25d56535c6d5257f9f8a9b1f0"),
    "echoes": ("echoes.json", "82a8532ab5c6ce89cbceebbedc6bfb950b1cc05ac16fc7c231c3027641800edb"),
    "horizon": ("horizon/cases.json", "820154c67be8bc981fb7ac26e041d49149133d1a968e92b026ae5f97b0aa7d40"),
    "alternate_words": ("alternate_words.json", "9a27d39aab9618adc3414012fcbf1daae69c1994df8835cbfa9e1d51940a54e5"),
    "skyline": ("skyline/cases.json", "a0e2b9397b1fed32c73afae0c14c5432c64aa6416ee5153b983aa18169480576"),
    "echoes12": ("echoes12.json", "33ec00304e9eb0b3778462e8d96435f0e6caf6ca571a15bafd8afe991681cec3"),
    "harbor": ("harbor/cases.json", "0e81d01525f999d960633be70fa880c77aacd1e2b148980a061b0002233782d2"),
    "harbor_words": ("harbor_words.json", "07ee75570428f4527c962a77e26357817abbe4fe11d53b9e0ea754f7c70ef807"),
    "reef": ("reef/cases.json", "a320780c69c6faedfb986e819cb1c12ec2ff18d5edff9652fd97664689fe20a9"),
    "reef_words": ("reef_words.json", "2cf8c49c81c2097e24fcf4afe091fed69af55cd55eed74bf60259f5827d13328"),
    "dune": ("dune/cases.json", "28dc0d69430c17edf7aa9e98449d08a7c0233cc936494f605b9251aedfd020e0"),
    "dune_words": ("dune_words.json", "ce65d4dd0d11ef9ca722b199ab0ce0677fa2a51358d2482b75b1fabc1a4609ec"),
    "summit": ("summit/cases.json", "1055016878bf35e1208f92a8f3b125558f8e75fc8fcd6954378397088b0056bd"),
    "summit_words": ("summit_words.json", "bbfd327a13e8d2ea84ff3553db8ca594120da02d21fc8b2918cbb933281c2414"),
    "grove": ("grove/cases.json", "68f414aa9f1b6dc5badf762730217f8b685167d101a1a9610b175e5cf617bfb5"),
    "grove_words": ("grove_words.json", "c3790a7bfa6ba703b190c6eff1e9601ce9a417ae98dc786ac4fadbf5b9ad84d5"),
    "cedar": ("cedar/cases.json", "4da91b71c833ef3f7234ab3b49ce890bf06473c50626ec7fe403ecdf2920e700"),
    "cedar_words": ("cedar_words.json", "02838f4ed3b82ccc298e6a5acce3fe92ced7d1109ec42a89fbb15df08d80f6e6"),
    "maple": ("maple/cases.json", "d1615f98eb6c562b1f23d46cef19021e379ecccc90926a82acde3b23864ce702"),
    "maple_words": ("maple_words.json", "f8942aef2da260b98a51be4ad80273cc59dea7d9e364d5a3085329b5305d0434"),
    "pine": ("pine/cases.json", "1c10b43ffb85cc433695f4c6146fbe1b383bd89861646596453812650ca21dee"),
    "pine_words": ("pine_words.json", "01046de80b63b5ea40ee48183b737582f76ac6f07cf1171d41df72e436e809aa"),
    "river": ("river/cases.json", "d30edc03ff06a8bad41824f86271f5b2fd9287ac7a9d965196312e12208e888d"),
    "river_words": ("river_words.json", "f22d0ff7b761c4915dc599096cee76da1b925e4c983813c189c37dcbbc7c63c5"),
    "meadow": ("meadow/cases.json", "82a106aa03bf608ad74348cf9289d6804ce4318b827bed1bfb1072c9b92af854"),
    "meadow_words": ("meadow_words.json", "63ffdb1e96afbd0c050a577fb6866626d1aaeeaa79c79f0cd0bce0e922d70681"),
    "orchard": ("orchard/cases.json", "40ff084612420a85f5184d091f73d815c8c2d259d9ab1d8abe64401f6280b7e9"),
    "orchard_words": ("orchard_words.json", "a7c46cba2b12e7f802f7ebc172df26491c59b458cec0049b6dfb2f7759ad733a"),
}


def _locked_data(group):
    filename, expected = LOCK[group]
    path = HERE / filename
    if digest(path) != expected:
        raise ValueError(f"题库输入已变更，请核对版本 {filename}")
    return json.loads(path.read_text(encoding="utf-8"))


def cases_for(group):
    rewrites = {
        "variants": (None, 10),
        "reworded": ("blind", 10),
        "novel": ("unseen", 10),
        "nextwords": ("fresh", 12),
        "echoes": ("nextset", 12),
        "alternate_words": ("vista", 12),
        "echoes12": ("horizon", 12),
        "harbor_words": ("horizon", 12),
        "reef_words": ("harbor", 12),
        "dune_words": ("reef", 12),
        "summit_words": ("dune", 12),
        "grove_words": ("summit", 12),
        "cedar_words": (("summit", "grove"), 24),
        "maple_words": ("cedar", 12),
        "pine_words": (("cedar", "maple"), 18),
        "river_words": (("cedar", "maple", "pine"), 18),
        "meadow_words": (("pine", "river"), 18),
        "orchard_words": ("meadow", 18),
    }
    if group in rewrites:
        # 仅换问句，保留原有参考 SQL、字段对应和行排序要求。
        source, count = rewrites[group]
        if isinstance(source, tuple):
            # 多来源改写先按业务域排列，域内保留来源批次及原题顺序。
            original = [case for name in source for case in cases_for(name)]
            original.sort(key=lambda c: "ATD".index(c["id"][0]))
        else:
            original = cases_for(source) if source else load_cases()
        data = _locked_data(group)
        cases = [dict(c, question=data[c["id"]]) for c in original if c["id"] in data]
        if len(cases) != len(data) or len(cases) != count:
            raise ValueError("改写题与原题编号不一致")
        return cases
    # 改写题沿用原题编号。按冻结顺序核对留出题，复算旧组不依赖以后新增的题库。
    occupied = {c["id"] for c in load_cases()}
    for batch, count in (
        ("holdout", 12),
        ("blind", 18),
        ("unseen", 24),
        ("fresh", 24),
        ("nextset", 18),
        ("vista", 18),
        ("horizon", 18),
        ("skyline", 18),
        ("harbor", 18),
        ("reef", 18),
        ("dune", 18),
        ("summit", 18),
        ("grove", 18),
        ("cedar", 36),
        ("maple", 18),
        ("pine", 30),
        ("river", 30),
        ("meadow", 30),
        ("orchard", 30),
    ):
        data = _locked_data(batch)
        ids = {c["id"] for c in data}
        if len(data) != count or len(ids) != count or not ids.isdisjoint(occupied):
            raise ValueError(f"{batch} 留出题须使用独立编号")
        if batch == group:
            return data
        occupied.update(ids)
    raise KeyError(group)
