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
REGION_NAME = (rf"(?:(?:{_NAMES})(?!语|文)|(?<![A-Za-z0-9_.-])(?<!商品)(?<!产品)"
               rf"(?<!product )(?<!Product )(?:{_CODES}|(?i:UK|USA))(?![A-Za-z0-9_.-]))")
_REGION = re.compile(REGION_NAME)


def canonical_region(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("region must be a string")
    name = value.strip().upper()
    code = REGION_ALIASES.get(name, name)
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise ValueError("region must be a two-letter market code")
    return code


def request_regions(text: str) -> list[str]:
    clean = re.sub(r"(?:商品|产品|product)\s*(?:ID|编号|标识)\s*[:：=]?\s*[A-Za-z0-9_.:-]+", " ", text, flags=re.I)
    return list(dict.fromkeys(canonical_region(match[0]) for match in _REGION.finditer(clean)))
