"""Build the downloaders selected by config."""

from __future__ import annotations

from ilgp.cerberus import CerberusClient
from ilgp.chains import REGISTRY
from ilgp.config import AppConfig
from ilgp.probes import PortalProbe, PriceILProbe
from ilgp.shufersal import ShufersalClient


def build_clients(
    cfg: AppConfig,
    only: set[str] | None = None,
) -> tuple[list[ShufersalClient | CerberusClient], list[PortalProbe | PriceILProbe]]:
    disabled = set(cfg.disabled_chains)
    downloads: list[ShufersalClient | CerberusClient] = []
    probes: list[PortalProbe | PriceILProbe] = []
    for spec in REGISTRY:
        if spec.key in disabled:
            continue
        if only is not None and spec.key not in only:
            continue
        if spec.kind == "shufersal":
            downloads.append(ShufersalClient(cfg, spec))
        elif spec.kind == "cerberus":
            downloads.append(CerberusClient(cfg, spec))
        elif spec.kind == "probe":
            probes.append(PortalProbe(cfg, spec))
        elif spec.kind == "priceil":
            probes.append(PriceILProbe(cfg, spec))
    return downloads, probes
