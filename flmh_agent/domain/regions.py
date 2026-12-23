import re

REGION_ALIASES = {
    "印尼": "ID", "印度尼西亚": "ID", "美国": "US", "美区": "US", "越南": "VN",
    "泰国": "TH", "英国": "GB", "英区": "GB", "马来西亚": "MY", "菲律宾": "PH",
    "日本": "JP", "加拿大": "CA", "澳大利亚": "AU", "新加坡": "SG", "中国": "CN",
    "UK": "GB", "USA": "US",
}
_NAMES = "|".join(name for name in REGION_ALIASES if not name.isascii())
_CODES = "|".join(sorted(set(REGION_ALIASES.values()) | {"UK", "USA"}, key=len, reverse=True))
# Do not extract a market from a language tag, product identifier, currency code or brand name.
REGION_NAME = (rf"(?:(?:{_NAMES})(?!语|文|盾)|(?<![A-Za-z0-9_.-])(?<!商品)(?<!产品)"
               rf"(?<!product )(?<!Product )(?:{_CODES}|(?i:UK|USA))(?![A-Za-z0-9_.-]))")
_REGION = re.compile(REGION_NAME)
QUOTED = re.compile(r"""“[^”\n]*”|「[^」\n]*」|‘[^’\n]*’|"[^"\n]*"|(?<![a-zA-Z])'[^'\n]*'(?![a-zA-Z])""")
LABELED_ID = re.compile(r"(?:(?:商品|产品)\s*(?:ID(?![A-Za-z0-9_-])|编号|标识)|product\s*ID(?![A-Za-z0-9_-]))"
                        r"\s*[:：=]?\s*([A-Za-z0-9][A-Za-z0-9_.:-]{0,95})(?![A-Za-z0-9_.:-])", re.I)
_MARKET_PREFIX = re.compile(r"(?:(?:^|[，,；;。、])\s*(?:请帮我|请|帮我)?(?:在|为|给)?|市场|地区|国家|站点|"
                            r"查询|搜索|检索|查找|查看|对比|比较|推荐|选品|改为|换成|改成|分别|查|找|搜|看)\s*[:：=]?\s*$")
_MARKET_JOIN = re.compile(r"\s*(?:和|与|及|以及|、|/|,|，)\s*")


def unquoted(text: str) -> str:
    """Keep offsets for slicing the original request, including punctuation inside product names."""
    return QUOTED.sub(lambda m: "\ufffc" * len(m[0]), text)


def region_matches(text: str) -> list[re.Match]:
    clean = LABELED_ID.sub(lambda m: " " * len(m[0]), unquoted(text))
    result = []
    for match in _REGION.finditer(clean):
        if match[0].isascii():
            before, after = clean[:match.start()], clean[match.end():]
            joined = result and _MARKET_JOIN.fullmatch(before[result[-1].end():])
            if re.search(r"\d\s*$", before) or not (
                joined or _MARKET_PREFIX.search(before) or re.match(r"\s*(?:市场|地区|站点|站\b)", after)
            ):
                continue
        result.append(match)
    return result


def canonical_region(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("region must be a string")
    name = value.strip().upper()
    code = REGION_ALIASES.get(name, name)
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise ValueError("region must be a two-letter market code")
    return code


def request_regions(text: str) -> list[str]:
    return list(dict.fromkeys(canonical_region(match[0]) for match in region_matches(text)))
