"""HTML DOM query wrapper for extensions with optional BeautifulSoup4 support.

Uses ``beautifulsoup4`` automatically when installed, and falls back seamlessly
to a lightweight pure-Python ``html.parser`` DOM engine supporting CSS tag,
``#id``, ``.class``, attribute selectors (``[attr]``, ``[attr=val]``,
``[attr*=val]``, ``[attr^=val]``, ``[attr$=val]``), descendant, ``>`` child
combinators, and comma-separated selectors.
"""

from __future__ import annotations

from html.parser import HTMLParser
import re

from .ext_crypto import ExtensionDependencyError

try:
    import bs4
    from bs4 import BeautifulSoup, Tag

    BS4_AVAILABLE = True
    BS4_VERSION = str(getattr(bs4, "__version__", "") or "")
except ImportError:  # pragma: no cover - fallback tested separately
    bs4 = None  # type: ignore[assignment]
    BeautifulSoup = None  # type: ignore[assignment]
    Tag = None  # type: ignore[assignment]
    BS4_AVAILABLE = False
    BS4_VERSION = ""

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_SIMPLE_TOKEN_RE = re.compile(
    r"""
    (?P<tag>\*|[A-Za-z][A-Za-z0-9_-]*)?
    (?P<mods>(?:
        \#[A-Za-z0-9_:-]+
        |\.[A-Za-z0-9_:-]+
        |\[[^\]]+\]
        |:[A-Za-z-]+(?:\([^)]*\))?
    )*)
    """,
    re.VERBOSE,
)


def require_bs4(feature: str = "BeautifulSoup4 HTML parsing") -> None:
    """Verify ``beautifulsoup4`` is installed or raise an actionable error."""
    if not BS4_AVAILABLE or BeautifulSoup is None:
        raise ExtensionDependencyError(
            "beautifulsoup4",
            f"{feature} requires the optional 'beautifulsoup4' package. "
            "Install it with: pip install beautifulsoup4",
        )


class _Node:
    """Minimal stdlib DOM tree node when BeautifulSoup4 is absent."""

    __slots__ = ("tag", "attrs", "children", "parent", "text_parts")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _Node | None = None) -> None:
        self.tag = tag.lower()
        self.attrs = attrs
        self.children: list[_Node] = []
        self.parent = parent
        self.text_parts: list[str] = []

    def all_text(self) -> str:
        buf: list[str] = []

        def walk(node: _Node) -> None:
            for item in node.text_parts:
                buf.append(item)
            for child in node.children:
                walk(child)

        # Preserve order by collecting own + nested parts cleanly
        if not self.children:
            return "".join(self.text_parts)
        walk(self)
        return "".join(buf)


class _DomBuilder(HTMLParser):
    """Build a resilient DOM tree preserving text order cleanly."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", {})
        self.current = self.root
        # Store interleaved children/text as wrapper nodes or text on parent;
        # we attach lightweight ``_text`` markers in ``order`` per node via side dict.
        self._ordered_text: dict[int, list[str | _Node]] = {id(self.root): []}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs if k}
        node = _Node(tag_l, attr_map, parent=self.current)
        self.current.children.append(node)
        self._ordered_text.setdefault(id(self.current), []).append(node)
        self._ordered_text[id(node)] = []
        if tag_l not in _VOID_TAGS:
            self.current = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs if k}
        node = _Node(tag_l, attr_map, parent=self.current)
        self.current.children.append(node)
        self._ordered_text.setdefault(id(self.current), []).append(node)
        self._ordered_text[id(node)] = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        cursor: _Node | None = self.current
        while cursor is not None and cursor is not self.root:
            if cursor.tag == tag_l:
                self.current = cursor.parent or self.root
                return
            cursor = cursor.parent

    def handle_data(self, data: str) -> None:
        if not data:
            return
        self.current.text_parts.append(data)
        self._ordered_text.setdefault(id(self.current), []).append(data)

    def extract_text(self, node: _Node) -> str:
        parts: list[str] = []

        def walk(cur: _Node) -> None:
            for item in self._ordered_text.get(id(cur), ()):
                if isinstance(item, str):
                    parts.append(item)
                else:
                    walk(item)

        walk(node)
        return " ".join("".join(parts).split())


def _parse_attr_condition(expr: str) -> tuple[str, str, str]:
    expr = expr.strip()
    for op in ("*=", "^=", "$=", "="):
        if op in expr:
            name, val = expr.split(op, 1)
            val = val.strip().strip('"').strip("'")
            return name.strip().lower(), op, val
    return expr.lower(), "", ""


def _parse_selector_chain(selector: str) -> list[tuple[str, dict]]:
    """Parse one CSS selector branch (without commas) into ``(combinator, spec)``."""
    tokens = re.findall(r">|[^\s>]+", selector.strip())
    chain: list[tuple[str, dict]] = []
    combinator = "desc"
    for tok in tokens:
        if tok == ">":
            combinator = "child"
            continue
        match = _SIMPLE_TOKEN_RE.fullmatch(tok)
        if not match:
            raise ValueError(f"Unsupported CSS selector token: {tok}")
        tag = (match.group("tag") or "").lower()
        mods_raw = match.group("mods") or ""
        node_id = ""
        classes: list[str] = []
        attrs: list[tuple[str, str, str]] = []
        pseudos: list[str] = []
        idx = 0
        while idx < len(mods_raw):
            ch = mods_raw[idx]
            if ch == "#":
                end = idx + 1
                while end < len(mods_raw) and mods_raw[end] not in "#.[:":
                    end += 1
                node_id = mods_raw[idx + 1 : end]
                idx = end
            elif ch == ".":
                end = idx + 1
                while end < len(mods_raw) and mods_raw[end] not in "#.[:":
                    end += 1
                classes.append(mods_raw[idx + 1 : end])
                idx = end
            elif ch == "[":
                end = mods_raw.find("]", idx + 1)
                if end == -1:
                    raise ValueError(f"Unclosed attribute selector: {tok}")
                attrs.append(_parse_attr_condition(mods_raw[idx + 1 : end]))
                idx = end + 1
            elif ch == ":":
                end = idx + 1
                while end < len(mods_raw) and mods_raw[end] not in "#.[:":
                    end += 1
                pseudos.append(mods_raw[idx + 1 : end].lower())
                idx = end
            else:
                idx += 1
        chain.append((
            combinator,
            {
                "tag": tag,
                "id": node_id,
                "classes": classes,
                "attrs": attrs,
                "pseudos": pseudos,
            },
        ))
        combinator = "desc"
    return chain


def _matches_spec(node: _Node, spec: dict) -> bool:
    if node.tag == "document":
        return False
    tag = spec["tag"]
    if tag and tag != "*" and node.tag != tag:
        return False
    if spec["id"] and node.attrs.get("id", "") != spec["id"]:
        return False
    if spec["classes"]:
        class_set = set(node.attrs.get("class", "").split())
        if any(c not in class_set for c in spec["classes"]):
            return False
    for name, op, expected in spec["attrs"]:
        if name not in node.attrs:
            return False
        actual = node.attrs[name]
        if op == "=" and actual != expected:
            return False
        if op == "*=" and expected not in actual:
            return False
        if op == "^=" and not actual.startswith(expected):
            return False
        if op == "$=" and not actual.endswith(expected):
            return False
    for pseudo in spec["pseudos"]:
        if pseudo == "first-child":
            if node.parent is None or not node.parent.children or node.parent.children[0] is not node:
                return False
        elif pseudo == "last-child":
            if node.parent is None or not node.parent.children or node.parent.children[-1] is not node:
                return False
    return True


def _matches_chain(node: _Node, chain: list[tuple[str, dict]], boundary: _Node) -> bool:
    if not chain or not _matches_spec(node, chain[-1][1]):
        return False
    cur = node
    for idx in range(len(chain) - 2, -1, -1):
        comb_to_child = chain[idx + 1][0]
        spec = chain[idx][1]
        if comb_to_child == "child":
            parent = cur.parent
            if parent is None or parent is boundary or not _matches_spec(parent, spec):
                return False
            cur = parent
        else:
            parent = cur.parent
            matched = False
            while parent is not None and parent is not boundary:
                if _matches_spec(parent, spec):
                    cur = parent
                    matched = True
                    break
                parent = parent.parent
            if not matched:
                return False
    return True


class ExtElement:
    """Unified element wrapper backed by BeautifulSoup Tag or stdlib ``_Node``."""

    def __init__(self, raw, builder: _DomBuilder | None = None) -> None:
        self._raw = raw
        self._builder = builder

    @property
    def tag(self) -> str:
        if self._builder is None:
            return str(getattr(self._raw, "name", "") or "").lower()
        return self._raw.tag

    @property
    def text(self) -> str:
        if self._builder is None:
            return " ".join(self._raw.get_text(" ", strip=True).split())
        return self._builder.extract_text(self._raw)

    def attr(self, name: str, default: str = "") -> str:
        key = name.lower()
        if self._builder is None:
            val = self._raw.get(key)
            if val is None:
                return default
            if isinstance(val, (list, tuple)):
                return " ".join(str(x) for x in val)
            return str(val)
        return str(self._raw.attrs.get(key, default))

    def select(self, selector: str) -> list[ExtElement]:
        if self._builder is None:
            return [ExtElement(el) for el in self._raw.select(selector)]
        out: list[ExtElement] = []
        seen: set[int] = set()
        branches = [b.strip() for b in selector.split(",") if b.strip()]
        chains = [_parse_selector_chain(branch) for branch in branches]

        def walk(node: _Node) -> None:
            for child in node.children:
                for chain in chains:
                    if _matches_chain(child, chain, self._raw):
                        key = id(child)
                        if key not in seen:
                            seen.add(key)
                            out.append(ExtElement(child, self._builder))
                        break
                walk(child)

        walk(self._raw)
        return out

    def select_one(self, selector: str) -> ExtElement | None:
        if self._builder is None:
            found = self._raw.select_one(selector)
            return ExtElement(found) if found is not None else None
        results = self.select(selector)
        return results[0] if results else None


class ExtDocument(ExtElement):
    """Parsed HTML document wrapper exposed to extensions via ``HttpClient.get_html``."""

    def __init__(self, html: str, *, force_stdlib: bool = False) -> None:
        text = str(html or "")
        if not force_stdlib and BS4_AVAILABLE and BeautifulSoup is not None:
            soup = BeautifulSoup(text, "html.parser")
            super().__init__(soup, None)
            self.backend = "bs4"
        else:
            builder = _DomBuilder()
            builder.feed(text)
            builder.close()
            super().__init__(builder.root, builder)
            self.backend = "stdlib"
