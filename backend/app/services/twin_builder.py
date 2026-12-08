"""Digital Twin bootstrapper.

Two ways a company's twin gets built:

* **From an uploaded CSV** (the real thing): the company's own suppliers,
  components, products and sites, with the supply links between them.
* **From the onboarding profile** when no CSV is given: one PLACEHOLDER
  supplier per operating country and one placeholder component per product, so
  country-level news can still be watched. Placeholders carry no numbers —
  no invented revenue, dependency or stock levels — and are flagged
  ``placeholder: True`` so every risk built on them says so. Uploading a CSV
  removes them.
"""
from __future__ import annotations

import re

from app.core.logging import get_logger
from app.models.entities import (
    Company,
    Edge,
    EdgeType,
    Node,
    NodeType,
)
from app.repositories import TwinRepository

logger = get_logger(__name__)

PLACEHOLDER = "placeholder"
INFERRED_LINKS = "supply_links_inferred"

# Relationship columns understood in an uploaded CSV. Each holds one or more
# node keys separated by ";" or "|" and creates edges FROM the row's node.
RELATION_COLUMNS: dict[str, EdgeType] = {
    "supplies": EdgeType.SUPPLIES,      # supplier row -> component/product keys
    "requires": EdgeType.REQUIRES,      # product row  -> component keys
    "produces": EdgeType.PRODUCES,      # factory row  -> product keys
    "delivers_to": EdgeType.DELIVERS,   # factory row  -> customer keys
}


def _split(csv_text: str, limit: int = 3) -> list[str]:
    parts = [p.strip() for p in (csv_text or "").replace(";", ",").split(",")]
    return [p for p in parts if p][:limit]


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_") or "x"


def split_keys(value: str) -> list[str]:
    """Keys from a relationship cell: "cmp_mcu; cmp_wafer" -> ["cmp_mcu", "cmp_wafer"]."""
    return [k.strip() for k in re.split(r"[;|]", value or "") if k.strip()]


def is_placeholder(node: Node) -> bool:
    return bool((node.attributes or {}).get(PLACEHOLDER))


class TwinBuilder:
    def __init__(self, session) -> None:
        self.session = session
        self.twin = TwinRepository(session)

    # ---- profile bootstrap --------------------------------------------------
    def bootstrap_from_profile(self, company: Company) -> int:
        """Create a placeholder twin from the company profile. No-op if one exists."""
        if self.twin.nodes(company.id):
            return 0

        countries = _split(company.countries) or ["Global"]
        products = _split(company.primary_products, limit=3) or ["Flagship Product"]
        flag = {PLACEHOLDER: True}

        nodes: list[Node] = []
        edges: list[Edge] = []

        supplier_keys: list[str] = []
        for country in countries:
            key = f"sup_{_slug(country)}"
            supplier_keys.append(key)
            nodes.append(Node(
                company_id=company.id, key=key, type=NodeType.SUPPLIER,
                name=f"{country} Primary Supplier", location=country, country=country,
                attributes={**flag, INFERRED_LINKS: True},
            ))

        factory_key = "fac_primary"
        nodes.append(Node(
            company_id=company.id, key=factory_key, type=NodeType.FACTORY,
            name="Primary Assembly Plant", location=countries[0], country=countries[0],
            attributes=dict(flag),
        ))
        customer_key = "cus_orders"
        nodes.append(Node(
            company_id=company.id, key=customer_key, type=NodeType.CUSTOMER,
            name="Customer Orders", location="Global", country="Global",
            attributes=dict(flag),
        ))

        for product in products:
            pkey = f"prd_{_slug(product)}"
            ckey = f"cmp_{_slug(product)}"
            nodes.append(Node(
                company_id=company.id, key=pkey, type=NodeType.PRODUCT,
                name=product, location=countries[0], country=countries[0],
                attributes=dict(flag),
            ))
            nodes.append(Node(
                company_id=company.id, key=ckey, type=NodeType.COMPONENT,
                name=f"{product} Key Component", location=countries[0], country=countries[0],
                attributes=dict(flag),
            ))
            edges.append(Edge(company_id=company.id, source_key=pkey, target_key=ckey, type=EdgeType.REQUIRES))
            edges.append(Edge(company_id=company.id, source_key=factory_key, target_key=pkey, type=EdgeType.PRODUCES))
            for skey in supplier_keys:
                edges.append(Edge(company_id=company.id, source_key=skey, target_key=ckey, type=EdgeType.SUPPLIES))
        edges.append(Edge(company_id=company.id, source_key=factory_key, target_key=customer_key, type=EdgeType.DELIVERS))

        self.session.add_all(nodes)
        self.session.add_all(edges)
        self.session.commit()
        logger.info("Bootstrapped placeholder twin for company %s: %d nodes, %d edges.",
                    company.id, len(nodes), len(edges))
        return len(nodes)

    # ---- placeholders ---------------------------------------------------------
    def remove_placeholders(self, company_id: int) -> int:
        """Delete placeholder nodes (and their edges) once real data arrives."""
        nodes = [n for n in self.twin.nodes(company_id) if is_placeholder(n)]
        if not nodes:
            return 0
        keys = {n.key for n in nodes}
        for edge in self.twin.edges(company_id):
            if edge.source_key in keys or edge.target_key in keys:
                self.session.delete(edge)
        for node in nodes:
            self.session.delete(node)
        self.session.commit()
        logger.info("Removed %d placeholder node(s) for company %s.", len(nodes), company_id)
        return len(nodes)

    # ---- explicit CSV relationships ------------------------------------------
    def add_relationships(self, company_id: int, rows: list[tuple[str, str, str]]) -> tuple[int, list[str]]:
        """Create edges from (source_key, column, cell) triples of an upload.

        Returns (edges_created, problems). Unknown keys are reported, not guessed.
        """
        known = {n.key for n in self.twin.nodes(company_id)}
        existing = {(e.source_key, e.target_key, e.type) for e in self.twin.edges(company_id)}
        made, problems = 0, []
        for source, column, cell in rows:
            etype = RELATION_COLUMNS[column]
            for target in split_keys(cell):
                if target not in known:
                    problems.append(f"{source}.{column}: unknown key '{target}'")
                    continue
                if (source, target, etype) in existing:
                    continue
                self.session.add(Edge(company_id=company_id, source_key=source,
                                      target_key=target, type=etype))
                existing.add((source, target, etype))
                made += 1
        self.session.commit()
        return made, problems

    # ---- CSV edge auto-wiring ------------------------------------------------
    def autowire_edges(self, company_id: int) -> int:
        """Fill in relationships the CSV didn't state, by node-type convention.

        Only for relationship types that have NO edges yet. SUPPLIES links
        are the one that matters for attribution, so when they must be guessed
        each supplier is linked to the components in its own country (or, if
        none, to every component) and flagged ``supply_links_inferred`` so
        risks built on it say the links are inferred.
        """
        nodes = self.twin.nodes(company_id)
        if not nodes:
            return 0
        edges = self.twin.edges(company_id)
        existing = {(e.source_key, e.target_key) for e in edges}
        present_types = {e.type for e in edges}
        by_type: dict[NodeType, list[Node]] = {}
        for n in nodes:
            by_type.setdefault(n.type, []).append(n)

        def link(src_list, dst_list, etype) -> int:
            made = 0
            for s in src_list:
                for d in dst_list:
                    if (s.key, d.key) in existing:
                        continue
                    self.session.add(Edge(company_id=company_id, source_key=s.key,
                                          target_key=d.key, type=etype))
                    existing.add((s.key, d.key))
                    made += 1
            return made

        suppliers = by_type.get(NodeType.SUPPLIER, [])
        components = by_type.get(NodeType.COMPONENT, [])
        products = by_type.get(NodeType.PRODUCT, [])
        factories = by_type.get(NodeType.FACTORY, [])
        customers = by_type.get(NodeType.CUSTOMER, [])
        made = 0
        if EdgeType.SUPPLIES not in present_types:
            targets = components or products
            for s in suppliers:
                local = [t for t in targets if t.country and t.country == s.country]
                made += link([s], local or targets, EdgeType.SUPPLIES)
                s.attributes = {**(s.attributes or {}), INFERRED_LINKS: True}
                self.session.add(s)
        if EdgeType.REQUIRES not in present_types:
            made += link(products, components, EdgeType.REQUIRES)
        if EdgeType.PRODUCES not in present_types:
            made += link(factories, products, EdgeType.PRODUCES)
        if EdgeType.DELIVERS not in present_types:
            made += link(factories, customers, EdgeType.DELIVERS)
        self.session.commit()
        return made


def data_quality(nodes: list[Node], edges: list[Edge]) -> int:
    """How much of what the risk engine needs is actually on file, 0-100.

    Counts real (non-placeholder) facts: suppliers with dependency share and
    alternates, components with stock coverage, products with revenue, and
    stated (not inferred) supply links. A profile-only twin scores low.
    """
    real = [n for n in nodes if not is_placeholder(n)]
    suppliers = [n for n in real if n.type == NodeType.SUPPLIER]
    components = [n for n in real if n.type == NodeType.COMPONENT]
    products = [n for n in real if n.type == NodeType.PRODUCT]
    if not suppliers:
        return 0
    supplied = {e.source_key for e in edges if e.type == EdgeType.SUPPLIES}

    def share(items, test) -> float:
        return sum(1 for i in items if test(i)) / len(items) if items else 0.0

    attrs = lambda n: n.attributes or {}  # noqa: E731
    checks = [
        share(suppliers, lambda n: attrs(n).get("dependency_share") is not None),
        share(suppliers, lambda n: attrs(n).get("alt_suppliers") is not None),
        share(suppliers, lambda n: n.key in supplied and not attrs(n).get(INFERRED_LINKS)),
        share(components, lambda n: attrs(n).get("coverage_days") is not None),
        share(products, lambda n: attrs(n).get("monthly_revenue") is not None),
    ]
    return int(round(100 * sum(checks) / len(checks)))
